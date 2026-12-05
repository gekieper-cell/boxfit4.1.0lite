import sys
import os
import csv
import io
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, send_file, Response
from flask_login import LoginManager, login_user, logout_user, login_required, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from models import db, User, Alumno, Clase, AsistenciaClase, Producto, Venta, Pago, EventoSeguridad, Interesado, Plan
from datetime import datetime, date, timedelta
from sqlalchemy import func, or_, inspect, text
from flask import session
import secrets
import pyotp
import qrcode
import qrcode.image.svg

# Horario de Argentina para "hoy", vencimientos y asistencia (Vercel corre en UTC)
os.environ['TZ'] = 'America/Argentina/Buenos_Aires'  # se fuerza: Vercel ya define TZ=UTC
if hasattr(__import__('time'), 'tzset'):
    __import__('time').tzset()

app = Flask(__name__)

# Configuración de Seguridad y Base de Datos
if os.environ.get('SECRET_KEY'):
    app.config['SECRET_KEY'] = os.environ['SECRET_KEY']
elif os.environ.get('DATABASE_URL'):
    # El repo es público: nunca usar una clave fija. Sin SECRET_KEY se deriva de DATABASE_URL, que es
    # secreta e igual en todos los servidores de Vercel (una clave al azar por servidor cortaba el login a mitad del 2FA).
    import hashlib
    app.config['SECRET_KEY'] = hashlib.sha256(('boxfit-sesion|' + os.environ['DATABASE_URL']).encode()).hexdigest()
    print(">>> AVISO: falta SECRET_KEY; se deriva de DATABASE_URL")
else:
    app.config['SECRET_KEY'] = secrets.token_hex(32)
    print(">>> AVISO: falta SECRET_KEY; se usa una clave temporal al azar")

# Límite de tamaño de lo que se sube (por ejemplo, el Excel de alumnos)
app.config['MAX_CONTENT_LENGTH'] = 5 * 1024 * 1024

# Cookies de sesión: solo por HTTPS en Vercel, no accesibles desde JS, y vencen a las 8 horas
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = os.environ.get('FLASK_DEBUG') != '1'
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=8)

MAX_INTENTOS = 20  # por usuario (desde cualquier IP); el límite fuerte es por IP
MINUTOS_BLOQUEO = 15
MAX_FALLOS_POR_IP = 5          # intentos fallidos desde una misma conexión en MINUTOS_BLOQUEO
MINUTOS_INACTIVIDAD = 60       # la sesión se cierra sola tras una hora sin uso

def ip_cliente():
    # Vercel pone la IP real del visitante en estas cabeceras (no las acepta del cliente)
    ip = request.headers.get('X-Real-IP') or (request.headers.get('X-Forwarded-For') or '').split(',')[0].strip()
    return (ip or request.remote_addr or '-')[:64]

def registrar_evento(tipo, detalle='', usuario=None):
    try:
        nombre = usuario or (current_user.username if current_user and current_user.is_authenticated else None)
        db.session.add(EventoSeguridad(tipo=tipo, ip=ip_cliente(), usuario=nombre, detalle=(detalle or '')[:300]))
        db.session.commit()
    except Exception:
        db.session.rollback()

def ip_bloqueada():
    desde = datetime.now() - timedelta(minutes=MINUTOS_BLOQUEO)
    fallos = db.session.query(func.count(EventoSeguridad.id)).filter(
        EventoSeguridad.ip == ip_cliente(), EventoSeguridad.fecha >= desde,
        EventoSeguridad.tipo.in_(['login_fallido', '2fa_fallido', 'sondeo'])).scalar() or 0
    return fallos >= MAX_FALLOS_POR_IP

# Configuración para PostgreSQL (Supabase) o SQLite local
db_url = os.environ.get('DATABASE_URL')
if db_url and db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql://", 1)

app.config['SQLALCHEMY_DATABASE_URI'] = db_url or 'sqlite:///gym.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db.init_app(app)

NOMBRE_LIBRE = 'Gimnasio libre (9 a 12) · Plan Libre'
DIAS_SEMANA = ['Lunes', 'Martes', 'Miércoles', 'Jueves', 'Viernes', 'Sábado', 'Domingo']

# ====================== INICIALIZACIÓN DE BASE DE DATOS ======================
with app.app_context():
    try:
        db.create_all()
    except Exception as e:
        db.session.rollback()
        print(f">>> ERROR creando tablas: {e}")

    # create_all no modifica tablas existentes: agregamos las columnas nuevas
    # del modelo que falten en la base (por ejemplo, en Supabase).
    try:
        inspector = inspect(db.engine)
        for tabla in db.metadata.sorted_tables:
            if not inspector.has_table(tabla.name):
                continue
            existentes = {c['name'] for c in inspector.get_columns(tabla.name)}
            for col in tabla.columns:
                if col.name in existentes:
                    continue
                tipo = col.type.compile(dialect=db.engine.dialect)
                with db.engine.begin() as conn:
                    conn.execute(text(f'ALTER TABLE {tabla.name} ADD COLUMN {col.name} {tipo}'))
                print(f">>> Columna agregada: {tabla.name}.{col.name}")
    except Exception as e:
        print(f">>> ERROR agregando columnas: {e}")

    # En Supabase: RLS activado sin políticas cierra el acceso por la API pública (anon).
    # La app se conecta como postgres, que ignora RLS, así que sigue funcionando.
    if db.engine.dialect.name == 'postgresql':
        tablas_viejas = ['user', 'alumno', 'clase', 'asistencia_clase', 'producto', 'venta']
        try:
            inspector = inspect(db.engine)
            with db.engine.begin() as conn:
                for nombre in [t.name for t in db.metadata.sorted_tables] + tablas_viejas:
                    if inspector.has_table(nombre):
                        conn.execute(text(f'ALTER TABLE public."{nombre}" ENABLE ROW LEVEL SECURITY'))
        except Exception as e:
            print(f">>> ERROR activando RLS: {e}")
    try:
        # Solo se crea un admin inicial si la base no tiene ningún usuario
        if User.query.count() == 0:
            clave_inicial = os.environ.get('ADMIN_PASSWORD') or secrets.token_urlsafe(9)
            admin_user = User(
                username='admin',
                password=generate_password_hash(clave_inicial),
                role='admin'
            )
            db.session.add(admin_user)
            db.session.commit()
            print(f">>> Usuario admin creado: admin / {clave_inicial}")
    except Exception as e:
        db.session.rollback()
        print(f">>> No se pudo crear admin (probablemente ya existe): {e}")

    # Catálogo inicial de la tienda (solo si no hay productos cargados); precio 0 = "consultar"
    try:
        if Producto.query.count() == 0:
            for nombre, descripcion in [
                ('Cabezal', 'Protector de cabeza para sparring'),
                ('Bucal', 'Protector bucal termomoldeable'),
                ('Soga', 'Soga de saltar con rulemanes'),
                ('Botella con logo', 'Botella del club'),
                ('Guantes con velcro', 'Cierre de abrojo, fáciles de poner'),
                ('Guantes acordonados', 'Ajuste con cordones'),
            ]:
                db.session.add(Producto(nombre=nombre, descripcion=descripcion, precio=0, stock=0, publicado=True))
            db.session.commit()
    except Exception as e:
        db.session.rollback()
        print(f">>> No se pudo cargar el catálogo inicial: {e}")

    # Grilla del club (del afiche de horarios); solo se carga si todavía no hay ninguna clase
    try:
        if Clase.query.count() == 0:
            grilla = [
                ('08:00', 'Boxeo', ['Lunes', 'Miércoles', 'Viernes']),
                ('08:10', 'Boxfit', ['Martes', 'Jueves']),
                ('17:00', 'Boxeo', ['Lunes', 'Miércoles', 'Viernes']),
                ('17:15', 'Box infantil', ['Martes', 'Jueves']),
                ('18:15', 'Boxfit', ['Lunes', 'Martes', 'Miércoles', 'Jueves', 'Viernes']),
                ('19:15', 'Boxfit', ['Lunes', 'Miércoles', 'Viernes']),
                ('20:15', 'Boxeo', ['Lunes', 'Martes', 'Jueves', 'Viernes']),
            ]
            for hora, nombre, dias in grilla:
                for dia in dias:
                    db.session.add(Clase(nombre=nombre, dia=dia, hora=hora, capacidad=20))
            db.session.commit()
    except Exception as e:
        db.session.rollback()
        print(f">>> No se pudo cargar la grilla inicial: {e}")

    # Sábado de 9 a 12: gimnasio libre para quienes tienen el plan Libre. Se agrega una sola vez
    # (queda marcado en el registro, así que si el profe lo borra no vuelve a aparecer).
    try:
        if not EventoSeguridad.query.filter_by(tipo='alta_sabado_libre').first():
            db.session.add(Clase(nombre=NOMBRE_LIBRE, dia='Sábado', hora='09:00', capacidad=30))
            db.session.add(EventoSeguridad(tipo='alta_sabado_libre', usuario='sistema', detalle='Sábado 9 a 12, plan Libre'))
            db.session.commit()
    except Exception as e:
        db.session.rollback()
        print(f">>> No se pudo agregar el sábado libre: {e}")

    # Planes iniciales a partir de lo que ya tienen cargado los alumnos
    try:
        if Plan.query.count() == 0:
            existentes = db.session.query(Alumno.tipo_clase, func.max(Alumno.valor_cuota)).filter(
                Alumno.tipo_clase != None, Alumno.tipo_clase != '').group_by(Alumno.tipo_clase).all()
            base = {'2 clases por semana': 12000, '3 clases por semana': 15000, 'Libre': 22000}
            base.update({n: v or 0 for n, v in existentes})
            for nombre, precio in base.items():
                db.session.add(Plan(nombre=nombre[:50], precio=precio))
            db.session.commit()
    except Exception as e:
        db.session.rollback()
        print(f">>> No se pudieron cargar los planes: {e}")

login_manager = LoginManager(app)
login_manager.login_view = 'login'

@login_manager.unauthorized_handler
def no_autorizado():
    # El ingreso es oculto: quien no está logueado vuelve a la página pública
    return redirect(url_for('index'))

@login_manager.user_loader
def load_user(user_id):
    user = User.query.get(int(user_id))
    # Una sesión vieja (antes de cerrar sesión o cambiar la contraseña) ya no sirve
    if user and session.get('sv') != (user.session_version or 0):
        return None
    return user

def cerrar_todas_las_sesiones(user):
    user.session_version = (user.session_version or 0) + 1

# Hash de una contraseña que no existe: se usa para que un usuario inexistente
# tarde lo mismo que uno real y no se pueda adivinar qué usuarios existen
HASH_FALSO = generate_password_hash(secrets.token_hex(16))

# ====================== DASHBOARD ======================

@app.route('/')
def index():
    # Visitantes: página pública del club. Staff logueado: dashboard.
    if not current_user.is_authenticated:
        return landing()
    return dashboard()

@app.route('/web')
def landing_publica():
    # Vista de la página pública aunque haya sesión iniciada
    return landing()

def landing():
    # Si la base falla, la página pública igual tiene que mostrarse (sin horarios ni tienda)
    try:
        clases = Clase.query.all()
        productos = Producto.query.filter(Producto.publicado.isnot(False)).order_by(Producto.categoria, Producto.nombre).all()
    except Exception:
        app.logger.exception('No se pudieron leer clases o productos para la landing')
        db.session.rollback()
        clases, productos = [], []
    orden = {d: i for i, d in enumerate(DIAS_SEMANA)}
    por_dia = {}
    for c in sorted(clases, key=lambda c: (orden.get(c.dia, 99), c.hora or '')):
        por_dia.setdefault(c.dia or 'A confirmar', []).append(c)
    whatsapp = ''.join(ch for ch in os.environ.get('WHATSAPP', '') if ch.isdigit())
    return render_template('landing.html', horarios=list(por_dia.items()), productos=productos, whatsapp=whatsapp)

DIAS_SIN_VENIR = 14

def alumnos_en_riesgo():
    """Alumnos activos (con al menos 14 días en el club) que no vinieron en los últimos 14 días."""
    limite = date.today() - timedelta(days=DIAS_SIN_VENIR)
    vinieron = db.session.query(AsistenciaClase.alumno_id).filter(AsistenciaClase.fecha > limite)
    return Alumno.query.filter(Alumno.activo == True, Alumno.estado == 'activo',
                               or_(Alumno.fecha_inicio == None, Alumno.fecha_inicio <= limite),
                               ~Alumno.id.in_(vinieron)).order_by(Alumno.nombre).all()

def ultimos_movimientos(cantidad=12):
    """Ventas y cobros de cuotas mezclados, del más nuevo al más viejo, y el total cobrado hoy."""
    hoy_ini = datetime.combine(date.today(), datetime.min.time())
    movs = [{'cuando': v.fecha, 'tipo': 'venta', 'texto': f'{v.cantidad} × {v.producto_nombre}',
             'quien': v.alumno.nombre if v.alumno else None, 'monto': v.monto}
            for v in Venta.query.order_by(Venta.fecha.desc()).limit(cantidad).all()]
    movs += [{'cuando': p.creado or datetime.combine(p.fecha, datetime.min.time()), 'tipo': 'cuota',
              'texto': f'Cuota · {p.metodo}', 'quien': p.alumno_rel.nombre if p.alumno_rel else None, 'monto': p.monto,
              'telefono': p.alumno_rel.telefono if p.alumno_rel else None, 'hasta': p.periodo_hasta}
             for p in Pago.query.order_by(Pago.id.desc()).limit(cantidad).all()]
    movs.sort(key=lambda m: m['cuando'], reverse=True)
    total_hoy = sum(m['monto'] for m in movs if m['cuando'] >= hoy_ini)
    return {'lista': movs[:cantidad], 'total_hoy': total_hoy}

def fecha_form(campo):
    valor = request.form.get(campo)
    try:
        return datetime.strptime(valor, '%Y-%m-%d').date() if valor else None
    except ValueError:
        return None

def historial_alumno(alumno, cantidad=25):
    """Pagos, asistencias y compras del alumno en una sola línea de tiempo, de lo más nuevo a lo más viejo."""
    items = [(p.creado or datetime.combine(p.fecha, datetime.min.time()), 'pago', f'Pagó la cuota · {p.metodo}', p.monto)
             for p in alumno.pagos[:cantidad]]
    items += [(datetime.combine(a.fecha, datetime.min.time()), 'asistencia',
               f'Vino a {a.clase_rel.nombre} ({a.clase_rel.hora})' if a.clase_rel else 'Vino a clase', None)
              for a in sorted(alumno.asistencias, key=lambda a: a.fecha, reverse=True)[:cantidad]]
    items += [(v.fecha, 'compra', f'Compró {v.cantidad} × {v.producto_nombre}', v.monto)
              for v in Venta.query.filter_by(alumno_id=alumno.id).order_by(Venta.fecha.desc()).limit(cantidad).all()]
    return sorted(items, key=lambda x: x[0], reverse=True)[:cantidad]

def cumpleanos_hoy():
    hoy = date.today()
    return [a for a in Alumno.query.filter(Alumno.activo == True, Alumno.fecha_nacimiento != None).all()
            if (a.fecha_nacimiento.month, a.fecha_nacimiento.day) == (hoy.month, hoy.day)]

def dashboard():
    hoy = date.today()
    fecha_alerta = hoy + timedelta(days=7)

    total_alumnos = Alumno.query.filter_by(activo=True, estado='activo').count()
    alumnos_vencidos = Alumno.query.filter(Alumno.activo == True, Alumno.estado == 'activo', Alumno.fecha_vencimiento < hoy).count()
    alumnos_alerta = Alumno.query.filter(Alumno.activo == True, Alumno.estado == 'activo', Alumno.fecha_vencimiento >= hoy, Alumno.fecha_vencimiento <= fecha_alerta).count()
    alumnos_pausados = Alumno.query.filter_by(activo=True, estado='pausado').count()

    # Cobranza del mes
    inicio_mes = hoy.replace(day=1)
    cobrado_mes = db.session.query(func.coalesce(func.sum(Pago.monto), 0)).filter(Pago.fecha >= inicio_mes).scalar()
    ventas_mes = db.session.query(func.coalesce(func.sum(Venta.monto), 0)).filter(Venta.fecha >= datetime.combine(inicio_mes, datetime.min.time())).scalar()
    esperado_mes = db.session.query(func.coalesce(func.sum(Alumno.valor_cuota), 0)).filter(Alumno.activo == True, Alumno.estado == 'activo').scalar()
    al_dia = total_alumnos - alumnos_vencidos
    pct_al_dia = round(al_dia * 100 / total_alumnos) if total_alumnos else 0

    # Asistencia: % de alumnos activos que vinieron al menos una vez en los últimos N días
    def pct_vinieron(dias):
        desde = hoy - timedelta(days=dias - 1)
        vinieron = db.session.query(func.count(func.distinct(AsistenciaClase.alumno_id))) \
            .join(Alumno, Alumno.id == AsistenciaClase.alumno_id) \
            .filter(AsistenciaClase.fecha >= desde, Alumno.activo == True, Alumno.estado == 'activo').scalar()
        return round(vinieron * 100 / total_alumnos) if total_alumnos else 0
    asist_30 = AsistenciaClase.query.filter(AsistenciaClase.fecha >= hoy - timedelta(days=29)).count()
    promedio_semanal = round(asist_30 / total_alumnos / (30 / 7), 1) if total_alumnos else 0
    asistencias_hoy = AsistenciaClase.query.filter_by(fecha=hoy).count()
    clases_hoy = Clase.query.filter_by(dia=DIAS_SEMANA[hoy.weekday()]).all()
    ultimos_alumnos = Alumno.query.filter_by(activo=True, estado='activo').order_by(Alumno.id.desc()).limit(10).all()
    productos = Producto.query.filter(Producto.stock > 0).all()

    stats = {
        'total_alumnos': total_alumnos,
        'alumnos_vencidos': alumnos_vencidos,
        'alumnos_alerta': alumnos_alerta,
        'vencen_ya': Alumno.query.filter(Alumno.activo == True, Alumno.estado == 'activo', Alumno.fecha_vencimiento >= hoy,
                                         Alumno.fecha_vencimiento <= hoy + timedelta(days=1)).order_by(Alumno.fecha_vencimiento).all(),
        'asistencias_hoy': asistencias_hoy,
        'clases_hoy': clases_hoy,
        'ultimos_alumnos': ultimos_alumnos,
        'productos': productos,
        'cumpleanos': cumpleanos_hoy(),
        'movimientos': ultimos_movimientos(),
        'rapidos': Producto.query.filter_by(rapido=True).order_by(Producto.nombre).all(),
        'alumnos_activos': Alumno.query.filter_by(activo=True).order_by(Alumno.nombre).all(),
        'alumnos_pausados': alumnos_pausados,
        'cobrado_mes': cobrado_mes,
        'ventas_mes': ventas_mes,
        'esperado_mes': esperado_mes,
        'al_dia': al_dia,
        'pct_al_dia': pct_al_dia,
        'pct_asist_7': pct_vinieron(7),
        'pct_asist_30': pct_vinieron(30),
        'promedio_semanal': promedio_semanal,
        'en_riesgo': alumnos_en_riesgo(),
        'deudores': Alumno.query.filter(Alumno.activo == True, Alumno.estado == 'activo', Alumno.fecha_vencimiento < hoy).order_by(Alumno.fecha_vencimiento).limit(5).all(),
        'hay_clases': Clase.query.count() > 0,
        'hay_precios': Producto.query.filter(Producto.precio > 0).count() > 0,
        'whatsapp': bool(os.environ.get('WHATSAPP')),
        'interesados_nuevos': Interesado.query.filter_by(estado='nuevo').count(),
    }

    return render_template('dashboard.html', stats=stats, hoy=hoy)

# ====================== LOGIN / LOGOUT ======================

@app.route('/admin', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('index'))
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        user = User.query.filter_by(username=username).first()

        if ip_bloqueada():
            registrar_evento('ip_bloqueada', f'intento con usuario "{username}"', usuario=username)
            flash(f'Demasiados intentos fallidos desde tu conexión. Probá de nuevo en {MINUTOS_BLOQUEO} minutos.', 'error')
        elif user and user.bloqueado_hasta and user.bloqueado_hasta > datetime.now():
            flash(f'Demasiados intentos fallidos. Probá de nuevo en {MINUTOS_BLOQUEO} minutos.', 'error')
        elif user and check_password_hash(user.password, password):
            if user.totp_secret:
                # Contraseña correcta: falta el código de la app autenticadora
                session['2fa_uid'] = user.id
                session['2fa_desde'] = datetime.now().timestamp()
                return redirect(url_for('verificar_2fa'))
            return completar_login(user)
        else:
            if not user:
                check_password_hash(HASH_FALSO, password)
            registrar_fallo(user)
            registrar_evento('login_fallido', f'usuario "{username}"', usuario=username)
            flash('Usuario o contraseña incorrectos', 'error')

    return render_template('login.html', paso='clave')

@app.route('/admin/codigo', methods=['GET', 'POST'])
def verificar_2fa():
    uid = session.get('2fa_uid')
    # El paso del código vence a los 5 minutos de haber puesto la contraseña
    if not uid or datetime.now().timestamp() - session.get('2fa_desde', 0) > 300:
        session.pop('2fa_uid', None)
        return redirect(url_for('login'))
    user = User.query.get(uid)
    if not user or not user.totp_secret:
        session.pop('2fa_uid', None)
        return redirect(url_for('login'))

    if request.method == 'POST':
        if ip_bloqueada() or (user.bloqueado_hasta and user.bloqueado_hasta > datetime.now()):
            session.pop('2fa_uid', None)
            flash(f'Demasiados intentos fallidos. Probá de nuevo en {MINUTOS_BLOQUEO} minutos.', 'error')
            return redirect(url_for('login'))
        codigo = request.form.get('codigo', '').replace(' ', '')
        paso = paso_totp_valido(user.totp_secret, codigo)
        # Cada código sirve una sola vez, aunque siga vigente en la app
        if paso is not None and paso > (user.ultimo_totp or 0):
            user.ultimo_totp = paso
            session.pop('2fa_uid', None)
            return completar_login(user)
        registrar_fallo(user)
        registrar_evento('2fa_fallido', 'código incorrecto o repetido', usuario=user.username)
        flash('Código incorrecto. Usá el código de 6 dígitos que muestra la app.', 'error')

    return render_template('login.html', paso='codigo')

def paso_totp_valido(secreto, codigo):
    """Devuelve el paso de 30 s del código si es válido (tolerancia de ±1 paso), o None."""
    totp = pyotp.TOTP(secreto)
    ahora = datetime.now().timestamp()
    for desvio in (0, -1, 1):
        t = ahora + desvio * totp.interval
        if secrets.compare_digest(totp.at(t), codigo or ''):
            return int(t // totp.interval)
    return None

def registrar_fallo(user):
    if not user:
        return
    user.intentos_fallidos = (user.intentos_fallidos or 0) + 1
    if user.intentos_fallidos >= MAX_INTENTOS:
        user.bloqueado_hasta = datetime.now() + timedelta(minutes=MINUTOS_BLOQUEO)
        user.intentos_fallidos = 0
    db.session.commit()

def completar_login(user):
    user.intentos_fallidos = 0
    user.bloqueado_hasta = None
    db.session.commit()
    session.clear()  # sesión nueva desde cero al entrar
    session.permanent = True
    session['sv'] = user.session_version or 0
    session['ultima'] = datetime.now().timestamp()
    login_user(user)
    registrar_evento('login_ok', 'con 2FA' if user.totp_secret else 'sin 2FA', usuario=user.username)
    return redirect(url_for('index'))

@app.route('/logout', methods=['POST'])
@login_required
def logout():
    # Invalida también cualquier copia de la cookie (por ejemplo, si alguien la robó)
    registrar_evento('logout')
    cerrar_todas_las_sesiones(current_user)
    db.session.commit()
    logout_user()
    session.clear()
    return redirect(url_for('index'))

@app.before_request
def controles_de_sesion():
    if request.endpoint in (None, 'static') or not current_user.is_authenticated:
        return
    ahora = datetime.now().timestamp()
    # Cierre automático por inactividad
    if ahora - session.get('ultima', ahora) > MINUTOS_INACTIVIDAD * 60:
        logout_user()
        session.clear()
        flash('Tu sesión se cerró por inactividad. Volvé a ingresar.', 'error')
        return redirect(url_for('login'))
    session['ultima'] = ahora
    # El administrador tiene que tener la verificación en dos pasos activa para usar el panel
    # 2FA obligatorio desactivado hasta que el sistema esté 100% operativo: se activa con FORZAR_2FA=1 en Vercel
    if os.environ.get('FORZAR_2FA') == '1' and current_user.role == 'admin' and not current_user.totp_secret and request.endpoint not in ('seguridad', 'logout'):
        flash('Por seguridad, activá la verificación en dos pasos para seguir usando el panel.', 'warning')
        return redirect(url_for('seguridad'))

# Trampas: rutas que solo buscan los bots que escanean sitios. Quien entra suma un intento fallido.
RUTAS_TRAMPA = ['/login', '/wp-admin', '/wp-login.php', '/.env', '/phpmyadmin', '/administrator',
                '/admin.php', '/.git/config', '/config.php', '/xmlrpc.php', '/server-status']
def trampa():
    registrar_evento('sondeo', request.path)
    return Response('Not Found', status=404, mimetype='text/plain')
for _ruta in RUTAS_TRAMPA:
    app.add_url_rule(_ruta, 'trampa' + _ruta.replace('/', '_').replace('.', '_').replace('-', '_'), trampa, methods=['GET', 'POST'])

# ====================== SEGURIDAD (2FA Y CONTRASEÑA) ======================

def qr_svg(uri):
    img = qrcode.make(uri, image_factory=qrcode.image.svg.SvgPathImage, box_size=8)
    return img.to_string(encoding='unicode')

@app.route('/seguridad', methods=['GET', 'POST'])
@login_required
def seguridad():
    user = current_user
    if request.method == 'POST':
        accion = request.form.get('accion')

        if accion == 'clave':
            actual = request.form.get('actual', '')
            nueva = request.form.get('nueva', '')
            if not check_password_hash(user.password, actual):
                flash('La contraseña actual no es correcta', 'danger')
            elif len(nueva) < 10:
                flash('La contraseña nueva tiene que tener al menos 10 caracteres', 'danger')
            elif nueva != request.form.get('repetir', ''):
                flash('Las contraseñas nuevas no coinciden', 'danger')
            else:
                user.password = generate_password_hash(nueva)
                # Cierra las demás sesiones abiertas y mantiene esta
                cerrar_todas_las_sesiones(user)
                db.session.commit()
                session['sv'] = user.session_version
                registrar_evento('clave_cambiada')
                flash('Contraseña cambiada. Se cerraron las demás sesiones abiertas.', 'success')

        elif accion == 'activar_2fa':
            secreto = session.get('2fa_nuevo')
            codigo = request.form.get('codigo', '').replace(' ', '')
            if secreto and pyotp.TOTP(secreto).verify(codigo, valid_window=1):
                user.totp_secret = secreto
                db.session.commit()
                session.pop('2fa_nuevo', None)
                registrar_evento('2fa_activado')
                flash('Verificación en dos pasos activada', 'success')
            else:
                flash('Código incorrecto. Escaneá el QR y usá el código que muestra la app.', 'danger')

        elif accion == 'desactivar_2fa':
            codigo = request.form.get('codigo', '').replace(' ', '')
            if user.totp_secret and pyotp.TOTP(user.totp_secret).verify(codigo, valid_window=1):
                user.totp_secret = None
                db.session.commit()
                registrar_evento('2fa_desactivado')
                flash('Verificación en dos pasos desactivada', 'success')
            else:
                flash('Código incorrecto. La verificación en dos pasos sigue activa.', 'danger')

        return redirect(url_for('seguridad'))

    qr = secreto = None
    if not user.totp_secret:
        # Secreto nuevo guardado en sesión hasta que se confirme con un código
        secreto = session.get('2fa_nuevo') or pyotp.random_base32()
        session['2fa_nuevo'] = secreto
        uri = pyotp.TOTP(secreto).provisioning_uri(name=user.username, issuer_name='Boxing Club Profe Medina')
        qr = qr_svg(uri)
    consulta = EventoSeguridad.query
    if user.role != 'admin':
        consulta = consulta.filter_by(usuario=user.username)
    eventos = consulta.order_by(EventoSeguridad.fecha.desc()).limit(40).all()
    return render_template('seguridad.html', qr=qr, secreto=secreto, eventos=eventos)

@app.errorhandler(Exception)
def error_interno(e):
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return e
    import traceback
    detalle = traceback.format_exc()
    app.logger.error(detalle)
    try:
        db.session.rollback()
    except Exception:
        pass
    # El detalle queda solo en los logs de Vercel, nunca en la respuesta
    if 'OperationalError' in detalle:
        return Response('No se pudo conectar con la base de datos. Revisá DATABASE_URL en Vercel.', status=500, mimetype='text/plain; charset=utf-8')
    return Response('Error interno', status=500, mimetype='text/plain')

@app.before_request
def proteger_csrf():
    # Un formulario enviado desde otro sitio no puede actuar con la sesión del profesor:
    # todo POST tiene que venir de esta misma web.
    if request.method == 'POST':
        origen = request.headers.get('Origin') or request.headers.get('Referer') or ''
        from urllib.parse import urlparse
        # Se compara solo el host: detrás del proxy de Vercel el esquema interno puede ser http.
        # Un POST sin Origin ni Referer también se rechaza (los navegadores siempre mandan uno).
        if urlparse(origen).netloc != request.host:
            app.logger.warning(f'POST bloqueado desde otro origen: {origen} -> {request.path}')
            return Response('Solicitud bloqueada', status=403, mimetype='text/plain')

@app.after_request
def cabeceras_seguridad(resp):
    resp.headers['X-Frame-Options'] = 'DENY'
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Referrer-Policy'] = 'same-origin'
    resp.headers['Permissions-Policy'] = 'camera=(), microphone=(), geolocation=(), payment=(), usb=()'
    resp.headers['Cross-Origin-Opener-Policy'] = 'same-origin'
    # Solo se ejecuta código de esta web; estilos y fuentes únicamente de Google Fonts y cdnjs
    resp.headers['Content-Security-Policy'] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdnjs.cloudflare.com; "
        "font-src 'self' https://fonts.gstatic.com https://cdnjs.cloudflare.com; img-src 'self' data:; "
        "connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'self'; object-src 'none'")
    if request.path != '/' and not request.path.startswith('/static'):
        # Las páginas del panel no se guardan en caché ni se indexan
        resp.headers['Cache-Control'] = 'no-store'
        resp.headers['X-Robots-Tag'] = 'noindex, nofollow'
    return resp

# ====================== ALUMNOS ======================

@app.route('/alumnos')
@login_required
def alumnos():
    hoy = date.today()
    filtro = request.args.get('filtro')
    query = Alumno.query.filter_by(activo=True, estado='activo')

    q = (request.args.get('q') or '').strip()
    if filtro == 'deudores':
        query = query.filter(Alumno.fecha_vencimiento < hoy)
    elif filtro == 'vencimientos':
        fecha_alerta = hoy + timedelta(days=7)
        query = query.filter(Alumno.fecha_vencimiento >= hoy, Alumno.fecha_vencimiento <= fecha_alerta)
    elif filtro == 'pausados':
        query = Alumno.query.filter_by(activo=True, estado='pausado')
    elif filtro == 'bajas':
        query = Alumno.query.filter_by(activo=False)
    elif filtro == 'riesgo':
        query = Alumno.query.filter(Alumno.id.in_([a.id for a in alumnos_en_riesgo()]))
    if q:
        query = query.filter(or_(Alumno.nombre.ilike(f'%{q}%'), Alumno.dni.ilike(f'%{q}%')))

    alumnos_list = query.order_by(Alumno.nombre).all()
    return render_template('alumnos.html', alumnos=alumnos_list, filtro_actual=filtro, q=q,
                           desde_30=hoy - timedelta(days=29))

@app.route('/alumno/nuevo', methods=['GET', 'POST'])
@login_required
def nuevo_alumno():
    if request.method == 'POST':
        fecha_inicio_str = request.form.get('fecha_inicio')
        ultimo_pago_str = request.form.get('ultimo_pago')
        fecha_inicio = datetime.strptime(fecha_inicio_str, '%Y-%m-%d').date() if fecha_inicio_str else date.today()
        ultimo_pago = datetime.strptime(ultimo_pago_str, '%Y-%m-%d').date() if ultimo_pago_str else None
        clases_totales = request.form.get('clases_totales') or 0
        valor_cuota = request.form.get('valor_cuota') or 15000

        nuevo = Alumno(
            nombre=request.form.get('nombre'),
            dni=request.form.get('dni'),
            telefono=request.form.get('telefono'),
            contacto_emergencia=request.form.get('contacto_emergencia'),
            telefono_emergencia=request.form.get('telefono_emergencia'),
            fecha_inicio=fecha_inicio,
            fecha_vencimiento=fecha_inicio + timedelta(days=30),
            ultimo_pago=ultimo_pago,
            tipo_clase=request.form.get('tipo_clase'),
            valor_cuota=float(valor_cuota),
            forma_pago=request.form.get('forma_pago'),
            fecha_nacimiento=fecha_form('fecha_nacimiento'),
            clases_totales=int(clases_totales),
            clases_restantes=int(clases_totales),
            activo=True,
            estado='activo',
            morosidad=False
        )
        try:
            db.session.add(nuevo)
            db.session.commit()
            flash('Alumno agregado exitosamente', 'success')
        except Exception:
            db.session.rollback()
            flash('No se pudo guardar: revisá que el DNI no esté repetido', 'danger')

        return redirect(url_for('alumnos'))

    return render_template('nuevo_alumno.html', planes=Plan.query.order_by(Plan.precio).all())

@app.route('/alumno/editar/<int:id>', methods=['GET', 'POST'])
@login_required
def editar_alumno(id):
    alumno = Alumno.query.get_or_404(id)

    if request.method == 'POST':
        alumno.nombre = request.form.get('nombre')
        alumno.dni = request.form.get('dni')
        alumno.telefono = request.form.get('telefono')
        alumno.contacto_emergencia = request.form.get('contacto_emergencia')
        alumno.telefono_emergencia = request.form.get('telefono_emergencia')
        alumno.tipo_clase = request.form.get('tipo_clase')
        valor_cuota = request.form.get('valor_cuota')
        if valor_cuota:
            alumno.valor_cuota = float(valor_cuota)
        alumno.forma_pago = request.form.get('forma_pago')
        clases_totales = request.form.get('clases_totales')
        if clases_totales:
            alumno.clases_totales = int(clases_totales)
        alumno.notas = request.form.get('notas')
        alumno.fecha_nacimiento = fecha_form('fecha_nacimiento')

        if request.form.get('dar_baja'):
            alumno.activo = False
            alumno.estado = 'inactivo'
            alumno.fecha_baja = date.today()
            alumno.motivo_baja = request.form.get('motivo_baja')

        try:
            db.session.commit()
            flash('Alumno actualizado', 'success')
        except Exception:
            db.session.rollback()
            flash('No se pudo actualizar: revisá que el DNI no esté repetido', 'danger')

        return redirect(url_for('alumnos'))

    return render_template('editar_alumno.html', alumno=alumno, planes=Plan.query.order_by(Plan.precio).all(), historial=historial_alumno(alumno))

@app.route('/alumno/eliminar/<int:id>', methods=['POST'])
@login_required
def eliminar_alumno(id):
    if current_user.role != 'admin':
        flash('Solo un administrador puede hacer esto', 'danger')
        return redirect(url_for('alumnos'))
    alumno = Alumno.query.get_or_404(id)
    alumno.activo = False
    alumno.estado = 'inactivo'
    alumno.fecha_baja = date.today()
    db.session.commit()
    flash('Alumno dado de baja', 'success')
    return redirect(url_for('alumnos'))

@app.route('/alumno/reactivar/<int:id>', methods=['POST'])
@login_required
def reactivar_alumno(id):
    alumno = Alumno.query.get_or_404(id)
    alumno.activo = True
    alumno.estado = 'activo'
    alumno.fecha_pausa = None
    alumno.motivo_pausa = None
    db.session.commit()
    flash('Alumno reactivado', 'success')
    return redirect(url_for('alumnos'))

@app.route('/alumno/pago/<int:id>', methods=['POST'])
@login_required
def registrar_pago(id):
    alumno = Alumno.query.get_or_404(id)
    hoy = date.today()
    try:
        monto = float(request.form.get('monto') or alumno.valor_cuota or 0)
        meses = max(1, min(12, int(request.form.get('meses') or 1)))
        if monto <= 0:
            raise ValueError
    except ValueError:
        flash('Monto inválido', 'danger')
        return redirect(request.referrer or url_for('alumnos'))

    # Si paga antes de vencer, se extiende desde el vencimiento actual (no pierde días)
    base = alumno.fecha_vencimiento if alumno.fecha_vencimiento and alumno.fecha_vencimiento > hoy else hoy
    alumno.fecha_vencimiento = base + timedelta(days=30 * meses)
    alumno.ultimo_pago = hoy
    alumno.morosidad = False
    db.session.add(Pago(alumno_id=alumno.id, monto=monto, metodo=request.form.get('metodo') or 'Efectivo',
                        fecha=hoy, periodo_hasta=alumno.fecha_vencimiento, usuario_id=current_user.id))
    db.session.commit()
    flash(f'Pago de ${monto:,.0f} registrado. Vence el {alumno.fecha_vencimiento.strftime("%d/%m/%Y")}', 'success')
    return redirect(request.referrer or url_for('alumnos'))

@app.route('/pago/anular/<int:id>', methods=['POST'])
@login_required
def anular_pago(id):
    if current_user.role != 'admin':
        flash('Solo un administrador puede anular pagos', 'danger')
        return redirect(url_for('pagos'))
    pago = Pago.query.get_or_404(id)
    alumno = pago.alumno_rel
    db.session.delete(pago)
    # Recalcular vencimiento según el último pago que queda
    ultimo = Pago.query.filter(Pago.alumno_id == alumno.id, Pago.id != id).order_by(Pago.fecha.desc(), Pago.id.desc()).first()
    alumno.fecha_vencimiento = ultimo.periodo_hasta if ultimo and ultimo.periodo_hasta else (alumno.fecha_inicio or date.today())
    alumno.ultimo_pago = ultimo.fecha if ultimo else None
    db.session.commit()
    registrar_evento('pago_anulado', f'pago #{id}')
    flash('Pago anulado', 'success')
    return redirect(request.referrer or url_for('pagos'))

# ====================== COBRANZAS ======================

def _rango_mes(mes_str):
    try:
        inicio = datetime.strptime(mes_str, '%Y-%m').date()
    except (TypeError, ValueError):
        inicio = date.today().replace(day=1)
    fin = (inicio.replace(day=28) + timedelta(days=4)).replace(day=1)
    return inicio, fin

@app.route('/pagos')
@login_required
def pagos():
    inicio, fin = _rango_mes(request.args.get('mes'))
    lista = Pago.query.filter(Pago.fecha >= inicio, Pago.fecha < fin).order_by(Pago.fecha.desc(), Pago.id.desc()).all()
    por_metodo = {}
    for p in lista:
        por_metodo[p.metodo] = por_metodo.get(p.metodo, 0) + p.monto
    deudores = Alumno.query.filter(Alumno.activo == True, Alumno.estado == 'activo', Alumno.fecha_vencimiento < date.today()) \
        .order_by(Alumno.fecha_vencimiento).all()
    # Caja de hoy: cuotas y ventas del día por medio de pago
    hoy_ini = datetime.combine(date.today(), datetime.min.time())
    caja = {}
    for p in Pago.query.filter(Pago.fecha == date.today()).all():
        caja.setdefault(p.metodo or 'Efectivo', [0, 0])[0] += p.monto
    for v in Venta.query.filter(Venta.fecha >= hoy_ini).all():
        caja.setdefault(v.metodo or 'Efectivo', [0, 0])[1] += v.monto
    return render_template('pagos.html', pagos=lista, total=sum(por_metodo.values()), por_metodo=por_metodo,
                           mes=inicio.strftime('%Y-%m'), deudores=deudores, hoy=date.today(), caja=caja)

@app.route('/pagos/exportar')
@login_required
def exportar_pagos():
    if current_user.role != 'admin':
        flash('Solo un administrador puede hacer esto', 'danger')
        return redirect(url_for('alumnos'))
    registrar_evento('exportacion', request.args.get('mes') or 'mes actual')
    inicio, fin = _rango_mes(request.args.get('mes'))
    lista = Pago.query.filter(Pago.fecha >= inicio, Pago.fecha < fin).order_by(Pago.fecha).all()
    output = io.StringIO()
    writer = csv.writer(output, delimiter=';')
    writer.writerow(['fecha', 'alumno', 'dni', 'monto', 'metodo', 'vence'])
    def celda(v):
        # Evita que Excel ejecute fórmulas escondidas en un nombre (inyección CSV)
        v = str(v or '')
        return "'" + v if v[:1] in ('=', '+', '-', '@') else v
    for p in lista:
        writer.writerow([p.fecha.strftime('%d/%m/%Y'), celda(p.alumno_rel.nombre), celda(p.alumno_rel.dni), f'{p.monto:.0f}', celda(p.metodo),
                         p.periodo_hasta.strftime('%d/%m/%Y') if p.periodo_hasta else ''])
    return Response('\ufeff' + output.getvalue(), mimetype='text/csv',
                    headers={'Content-Disposition': f'attachment; filename=cobranzas_{inicio.strftime("%Y-%m")}.csv'})

# Ojo: esta ruta usa una URL fija (no url_for) porque asi la llama el JS de alumnos.html
@app.route('/alumnos/pausar/<int:id>', methods=['POST'])
@login_required
def pausar_alumno(id):
    alumno = Alumno.query.get_or_404(id)
    motivo = request.form.get('motivo_pausa')
    motivo_otro = request.form.get('motivo_otro')
    alumno.estado = 'pausado'
    alumno.fecha_pausa = date.today()
    alumno.motivo_pausa = motivo_otro if (motivo == 'Otro' and motivo_otro) else motivo
    db.session.commit()
    flash('Alumno pausado', 'success')
    return redirect(url_for('alumnos'))

@app.route('/alumnos/plantilla')
@login_required
def descargar_plantilla_alumnos():
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['nombre', 'dni', 'telefono', 'tipo_clase', 'valor_cuota', 'fecha_inicio'])
    writer.writerow(['Juan Perez', '30111222', '5491122334455', 'Libre', '15000', '2026-01-15'])
    return Response(
        output.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': 'attachment; filename=plantilla_alumnos.csv'}
    )

@app.route('/alumnos/importar', methods=['POST'])
@login_required
def importar_alumnos_excel():
    if current_user.role != 'admin':
        flash('Solo un administrador puede hacer esto', 'danger')
        return redirect(url_for('alumnos'))
    registrar_evento('importacion', 'Excel de alumnos')
    archivo = request.files.get('archivo')
    if not archivo:
        flash('No se seleccionó ningún archivo', 'danger')
        return redirect(url_for('alumnos'))

    try:
        import openpyxl
    except ImportError:
        flash('Falta la librería openpyxl en el servidor (agregala a requirements.txt)', 'danger')
        return redirect(url_for('alumnos'))

    try:
        wb = openpyxl.load_workbook(archivo, data_only=True, read_only=True)
        hoja = wb.active
        creados = 0
        for fila in hoja.iter_rows(min_row=2, values_only=True):
            if not fila or not fila[0]:
                continue
            nombre, dni, telefono, tipo_clase, valor_cuota, fecha_inicio_raw = (list(fila) + [None] * 6)[:6]
            if not dni or Alumno.query.filter_by(dni=str(dni)).first():
                continue
            fecha_inicio = fecha_inicio_raw if isinstance(fecha_inicio_raw, date) else date.today()
            nuevo = Alumno(
                nombre=nombre,
                dni=str(dni),
                telefono=str(telefono) if telefono else None,
                tipo_clase=tipo_clase,
                valor_cuota=float(valor_cuota) if valor_cuota else 15000.0,
                fecha_inicio=fecha_inicio,
                fecha_vencimiento=fecha_inicio + timedelta(days=30),
                activo=True,
                estado='activo',
                morosidad=False
            )
            db.session.add(nuevo)
            creados += 1
        db.session.commit()
        flash(f'Se importaron {creados} alumnos correctamente', 'success')
    except Exception as e:
        db.session.rollback()
        app.logger.exception('Error importando Excel')
        db.session.rollback()
        flash('No se pudo importar el archivo. Revisá que use la plantilla y que los montos sean números.', 'danger')

    return redirect(url_for('alumnos'))

# ====================== CLASES / ASISTENCIA ======================

@app.route('/clases')
@login_required
def clases():
    orden = {d: i for i, d in enumerate(DIAS_SEMANA)}
    todas_clases = sorted(Clase.query.all(), key=lambda c: (orden.get(c.dia, 99), c.hora or ''))
    por_dia = {}
    for c in todas_clases:
        por_dia.setdefault(c.dia or 'A confirmar', []).append(c)
    alumnos_activos = Alumno.query.filter_by(activo=True, estado='activo').order_by(Alumno.nombre).all()
    hoy_nombre = DIAS_SEMANA[date.today().weekday()]
    return render_template('clases.html', clases=todas_clases, por_dia=list(por_dia.items()),
                           alumnos_activos=alumnos_activos, hoy_nombre=hoy_nombre, dias_semana=DIAS_SEMANA)

@app.route('/clase/editar/<int:id>', methods=['POST'])
@login_required
def editar_clase(id):
    if current_user.role != 'admin':
        flash('No tenés permisos para esta acción', 'danger')
        return redirect(url_for('clases'))
    clase = Clase.query.get_or_404(id)
    clase.nombre = request.form.get('nombre', clase.nombre).strip() or clase.nombre
    clase.dia = request.form.get('dia', clase.dia)
    clase.hora = request.form.get('hora', clase.hora).strip() or clase.hora
    clase.capacidad = int(request.form.get('capacidad') or clase.capacidad or 20)
    db.session.commit()
    flash('Horario actualizado (ya se ve en la web)', 'success')
    return redirect(url_for('clases'))

@app.route('/clase/nueva', methods=['POST'])
@login_required
def nueva_clase():
    if current_user.role != 'admin':
        flash('No tenés permisos para esta acción', 'danger')
        return redirect(url_for('clases'))
    capacidad = request.form.get('capacidad') or 20
    clase = Clase(
        nombre=request.form.get('nombre'),
        dia=request.form.get('dia'),
        hora=request.form.get('hora'),
        capacidad=int(capacidad)
    )
    db.session.add(clase)
    db.session.commit()
    flash('Clase creada', 'success')
    return redirect(url_for('clases'))

@app.route('/clase/eliminar/<int:id>', methods=['POST'])
@login_required
def eliminar_clase(id):
    if current_user.role != 'admin':
        flash('No tenés permisos para esta acción', 'danger')
        return redirect(url_for('clases'))
    clase = Clase.query.get_or_404(id)
    db.session.delete(clase)
    db.session.commit()
    flash('Clase eliminada', 'success')
    return redirect(url_for('clases'))

@app.route('/asistencia/registrar', methods=['POST'])
@login_required
def registrar_asistencia():
    alumno_id = request.form.get('alumno_id')
    clase_id = request.form.get('clase_id')

    if alumno_id and clase_id:
        ya_existe = AsistenciaClase.query.filter_by(alumno_id=alumno_id, clase_id=clase_id, fecha=date.today()).first()
        if ya_existe:
            flash('El alumno ya estaba marcado presente hoy en esta clase', 'info')
        else:
            db.session.add(AsistenciaClase(alumno_id=alumno_id, clase_id=clase_id, fecha=date.today()))
            alumno = Alumno.query.get(alumno_id)
            if alumno:
                alumno.asistencia = (alumno.asistencia or 0) + 1
            db.session.commit()
            flash('Asistencia registrada', 'success')

    return redirect(url_for('clases'))

# ====================== MENÚ LATERAL CONFIGURABLE ======================

# clave: (texto, ícono, endpoint, solo admin)
MENU_ITEMS = {
    'inicio': ('Inicio', 'fa-gauge', 'index', False),
    'alumnos': ('Alumnos', 'fa-users', 'alumnos', False),
    'cobranzas': ('Cobranzas', 'fa-cash-register', 'pagos', False),
    'clases': ('Clases y horarios', 'fa-calendar-days', 'clases', False),
    'interesados': ('Interesados', 'fa-user-plus', 'interesados', False),
    'tienda': ('Tienda y ventas', 'fa-store', 'listar_ventas', True),
    'usuarios': ('Usuarios', 'fa-user-shield', 'usuarios', True),
}

def menu_de(user):
    """Lista [(clave, visible)] en el orden elegido por el usuario; los ítems nuevos van al final."""
    guardado = [x for x in (user.menu or '').split(',') if x.strip('-') in MENU_ITEMS]
    orden = [(x.lstrip('-'), not x.startswith('-')) for x in guardado]
    orden += [(k, True) for k in MENU_ITEMS if k not in [o[0] for o in orden]]
    return [(k, v) for k, v in orden if not MENU_ITEMS[k][3] or user.role == 'admin']

@app.context_processor
def menu_lateral():
    if not current_user.is_authenticated:
        return {}
    return {'menu_lateral': [(k, *MENU_ITEMS[k]) for k, visible in menu_de(current_user) if visible]}

@app.route('/configuracion', methods=['GET', 'POST'])
@login_required
def configuracion():
    if request.method == 'POST':
        claves = request.form.getlist('orden')
        visibles = set(request.form.getlist('visible'))
        current_user.menu = ','.join(k if k in visibles else '-' + k for k in claves if k in MENU_ITEMS)[:300]
        db.session.commit()
        flash('Menú guardado', 'success')
        return redirect(url_for('configuracion'))
    items = [(k, MENU_ITEMS[k][0], MENU_ITEMS[k][1], v) for k, v in menu_de(current_user)]
    return render_template('configuracion.html', items=items, planes=Plan.query.order_by(Plan.precio).all())

@app.route('/plan/guardar', methods=['POST'])
@login_required
def guardar_plan():
    if current_user.role != 'admin':
        flash('Solo un administrador puede cambiar los planes', 'danger')
        return redirect(url_for('configuracion'))
    nombre = (request.form.get('nombre') or '').strip()[:50]
    try:
        precio = max(0, float(request.form.get('precio') or 0))
    except ValueError:
        precio = 0
    plan = Plan.query.get(int(request.form['id'])) if (request.form.get('id') or '').isdigit() else None
    if not nombre:
        flash('El plan necesita un nombre', 'danger')
    elif plan:
        # Los alumnos del plan lo siguen: toman el nombre y el precio nuevos
        n = Alumno.query.filter_by(tipo_clase=plan.nombre).update({'tipo_clase': nombre, 'valor_cuota': precio})
        plan.nombre, plan.precio = nombre, precio
        db.session.commit()
        flash(f'Plan actualizado. Se cambió la cuota de {n} alumno(s).', 'success')
    elif Plan.query.filter_by(nombre=nombre).first():
        flash('Ya existe un plan con ese nombre', 'danger')
    else:
        db.session.add(Plan(nombre=nombre, precio=precio))
        db.session.commit()
        flash('Plan agregado', 'success')
    return redirect(url_for('configuracion') + '#planes')

@app.route('/plan/<int:id>/eliminar', methods=['POST'])
@login_required
def eliminar_plan(id):
    if current_user.role == 'admin':
        plan = Plan.query.get_or_404(id)
        if Alumno.query.filter_by(tipo_clase=plan.nombre, activo=True).count():
            flash('Ese plan tiene alumnos activos: cambiales el plan antes de borrarlo', 'danger')
        else:
            db.session.delete(plan)
            db.session.commit()
            flash('Plan eliminado', 'success')
    return redirect(url_for('configuracion') + '#planes')

# ====================== CHECK-IN DEL ALUMNO (DNI / QR) ======================

def clase_para_checkin(ahora):
    """La clase de hoy con horario más cercano a ahora (hasta 3 horas de diferencia)."""
    hoy = DIAS_SEMANA[ahora.weekday()]
    mejor, menor = None, None
    for c in Clase.query.filter_by(dia=hoy).all():
        try:
            h, m = (int(x) for x in (c.hora or '').split(':')[:2])
        except ValueError:
            continue
        diff = abs((ahora.hour * 60 + ahora.minute) - (h * 60 + m))
        if diff <= 180 and (menor is None or diff < menor):
            mejor, menor = c, diff
    return mejor

@app.route('/checkin', methods=['GET', 'POST'])
def checkin():
    resultado = None
    if request.method == 'POST':
        hace_1h = datetime.now() - timedelta(hours=1)
        fallos = db.session.query(func.count(EventoSeguridad.id)).filter(
            EventoSeguridad.ip == ip_cliente(), EventoSeguridad.tipo == 'checkin_fallido', EventoSeguridad.fecha >= hace_1h).scalar() or 0
        dni = ''.join(ch for ch in (request.form.get('dni') or '') if ch.isdigit())[-3:]
        # Se identifica con los últimos 3 números del DNI; si coinciden varios, el alumno elige su nombre
        candidatos = Alumno.query.filter(Alumno.activo == True, Alumno.dni.like(f'%{dni}')).order_by(Alumno.nombre).all()             if len(dni) == 3 and fallos < 10 else []
        elegido = request.form.get('alumno_id', '')
        if elegido.isdigit():
            candidatos = [a for a in candidatos if a.id == int(elegido)]
        alumno = candidatos[0] if len(candidatos) == 1 else None
        if len(candidatos) > 1:
            return render_template('checkin.html', resultado=None, opciones=candidatos, dni=dni)
        if fallos >= 10:
            resultado = {'tipo': 'error', 'texto': 'Demasiados intentos. Avisale al profe.'}
        elif not alumno:
            registrar_evento('checkin_fallido', f'DNI {dni[-3:] if dni else "-"}', usuario='-')
            resultado = {'tipo': 'error', 'texto': 'No encontramos un alumno con esos 3 números. Revisalos o avisale al profe.'}
        else:
            clase = clase_para_checkin(datetime.now())
            if not clase:
                resultado = {'tipo': 'error', 'texto': f'Hola {alumno.nombre.split()[0]}, ahora no hay ninguna clase en la grilla.'}
            elif 'plan libre' in (clase.nombre or '').lower() and 'libre' not in (alumno.tipo_clase or '').lower():
                resultado = {'tipo': 'error', 'texto': f'Hola {alumno.nombre.split()[0]}, el sábado libre es solo para quienes tienen el plan Libre. Consultá con el profe.'}
            else:
                ya = AsistenciaClase.query.filter_by(alumno_id=alumno.id, clase_id=clase.id, fecha=date.today()).first()
                if not ya:
                    db.session.add(AsistenciaClase(alumno_id=alumno.id, clase_id=clase.id, fecha=date.today()))
                    alumno.asistencia = (alumno.asistencia or 0) + 1
                    db.session.commit()
                resultado = {'tipo': 'ok', 'texto': f'¡Hola {alumno.nombre.split()[0]}! Quedaste presente en {clase.nombre} de las {clase.hora}.',
                             'aviso': 'Tu cuota está vencida. Pasá a regularizarla con el profe.' if alumno.vencido else None}
    return render_template('checkin.html', resultado=resultado)

@app.route('/checkin/qr')
@login_required
def checkin_qr():
    return render_template('checkin_qr.html', qr=qr_svg(url_for('checkin', _external=True)), url=url_for('checkin', _external=True))

# ====================== PRODUCTOS / VENTAS ======================

@app.route('/productos')
@login_required
def listar_productos():
    return redirect(url_for('listar_ventas'))

CATEGORIAS_PRODUCTO = ['Equipamiento', 'Bebidas', 'Snacks y barritas', 'Otros']

@app.route('/producto/nuevo', methods=['GET', 'POST'])
@login_required
def nuevo_producto():
    if current_user.role != 'admin':
        flash('No tenés permisos para esta acción', 'danger')
        return redirect(url_for('index'))
    if request.method == 'POST':
        producto = Producto(
            nombre=request.form.get('nombre', '').strip(),
            descripcion=request.form.get('descripcion', '').strip() or None,
            categoria=request.form.get('categoria') if request.form.get('categoria') in CATEGORIAS_PRODUCTO else 'Otros',
            precio=float(request.form.get('precio') or 0),
            stock=int(request.form.get('stock') or 0),
            publicado=bool(request.form.get('publicado')),
            rapido=bool(request.form.get('rapido')),
            precio_web=bool(request.form.get('precio_web'))
        )
        db.session.add(producto)
        db.session.commit()
        flash('Producto agregado', 'success')
    return redirect(url_for('listar_ventas'))

@app.route('/producto/editar/<int:id>', methods=['POST'])
@login_required
def editar_producto(id):
    if current_user.role != 'admin':
        flash('No tenés permisos para esta acción', 'danger')
        return redirect(url_for('index'))
    p = Producto.query.get_or_404(id)
    p.nombre = request.form.get('nombre', p.nombre).strip() or p.nombre
    p.descripcion = request.form.get('descripcion', '').strip() or None
    if request.form.get('categoria') in CATEGORIAS_PRODUCTO:
        p.categoria = request.form.get('categoria')
    p.precio = float(request.form.get('precio') or 0)
    p.stock = int(request.form.get('stock') or 0)
    p.publicado = bool(request.form.get('publicado'))
    p.rapido = bool(request.form.get('rapido'))
    p.precio_web = bool(request.form.get('precio_web'))
    db.session.commit()
    flash(f'{p.nombre} guardado', 'success')
    return redirect(url_for('listar_ventas'))

@app.route('/producto/eliminar/<int:id>', methods=['POST'])
@login_required
def eliminar_producto(id):
    if current_user.role != 'admin':
        flash('No tenés permisos para esta acción', 'danger')
        return redirect(url_for('index'))
    p = Producto.query.get_or_404(id)
    if p.ventas:
        # Con ventas registradas no se borra: se oculta de la web para conservar el historial
        p.publicado = False
        p.stock = 0
        flash(f'{p.nombre} tiene ventas registradas: se ocultó de la web en vez de borrarse', 'success')
    else:
        db.session.delete(p)
        flash('Producto eliminado', 'success')
    db.session.commit()
    return redirect(url_for('listar_ventas'))

@app.route('/ventas')
@login_required
def listar_ventas():
    if current_user.role != 'admin':
        flash('No tenés permisos para acceder a esta sección', 'danger')
        return redirect(url_for('index'))

    ventas = Venta.query.order_by(Venta.fecha.desc()).all()
    productos = Producto.query.filter(Producto.stock > 0).all()
    catalogo = Producto.query.order_by(Producto.nombre).all()
    return render_template('ventas.html', ventas=ventas, productos=productos, catalogo=catalogo, categorias=CATEGORIAS_PRODUCTO)

@app.route('/venta/rapida', methods=['POST'])
@login_required
def venta_rapida():
    producto_id = request.form.get('producto_id')
    try:
        cantidad = int(request.form.get('cantidad', 1))
    except ValueError:
        cantidad = 0
    if cantidad < 1:
        flash('La cantidad tiene que ser 1 o más', 'danger')
        return redirect(request.referrer or url_for('index'))

    producto = Producto.query.get(producto_id) if producto_id else None
    if producto and producto.stock >= cantidad:
        venta = Venta(
            producto_id=producto.id,
            producto_nombre=producto.nombre,
            cantidad=cantidad,
            monto=producto.precio * cantidad,
            fecha=datetime.now(),
            usuario_id=current_user.id,
            metodo=request.form.get('metodo') if request.form.get('metodo') in ('Efectivo', 'Transferencia', 'Mercado Pago', 'Tarjeta') else 'Efectivo',
            alumno_id=int(request.form['alumno_id']) if (request.form.get('alumno_id') or '').isdigit() else None
        )
        producto.stock -= cantidad
        db.session.add(venta)
        db.session.commit()
        flash('Venta registrada', 'success')
    else:
        flash('Stock insuficiente o producto inválido', 'danger')

    # Desde Inicio vuelve mostrando la lista de movimientos, donde aparece la venta recién hecha
    destino = request.referrer or url_for('index')
    if destino.split('?')[0].rstrip('/').endswith(request.host):
        destino = url_for('index') + '#movimientos'
    return redirect(destino)

# ====================== INTERESADOS (CLASE GRATIS) ======================

ESTADOS_INTERESADO = [('nuevo', 'Nuevos'), ('contactado', 'Contactados'), ('prueba', 'Clase de prueba'),
                      ('alumno', 'Se anotaron'), ('perdido', 'No siguieron')]

@app.route('/clase-gratis', methods=['POST'])
def pedir_clase_gratis():
    # Formulario público de la web: campo trampa para bots y máximo 3 pedidos por conexión por hora
    nombre = (request.form.get('nombre') or '').strip()[:100]
    telefono = ''.join(ch for ch in (request.form.get('telefono') or '') if ch.isdigit() or ch == '+')[:30]
    if request.form.get('sitio_web'):
        return redirect(url_for('index'))
    hace_1h = datetime.now() - timedelta(hours=1)
    recientes = db.session.query(func.count(EventoSeguridad.id)).filter(
        EventoSeguridad.ip == ip_cliente(), EventoSeguridad.tipo == 'interesado_web', EventoSeguridad.fecha >= hace_1h).scalar() or 0
    if not nombre or len(telefono) < 8 or recientes >= 3:
        return redirect(url_for('index', pedido='error') + '#clase-gratis')
    db.session.add(Interesado(nombre=nombre, telefono=telefono, origen='web',
                              mensaje=(request.form.get('mensaje') or '').strip()[:300]))
    db.session.commit()
    registrar_evento('interesado_web', nombre, usuario='-')
    return redirect(url_for('index', pedido='ok') + '#clase-gratis')

@app.route('/interesados')
@login_required
def interesados():
    todos = Interesado.query.order_by(Interesado.fecha.desc()).all()
    columnas = [(clave, titulo, [i for i in todos if i.estado == clave]) for clave, titulo in ESTADOS_INTERESADO]
    return render_template('interesados.html', columnas=columnas, estados=ESTADOS_INTERESADO)

@app.route('/interesado/nuevo', methods=['POST'])
@login_required
def nuevo_interesado():
    nombre = (request.form.get('nombre') or '').strip()[:100]
    if nombre:
        db.session.add(Interesado(nombre=nombre, telefono=(request.form.get('telefono') or '').strip()[:30],
                                  mensaje=(request.form.get('mensaje') or '').strip()[:300], origen='manual'))
        db.session.commit()
        flash('Interesado agregado', 'success')
    return redirect(url_for('interesados'))

@app.route('/interesado/<int:id>/estado', methods=['POST'])
@login_required
def estado_interesado(id):
    i = Interesado.query.get_or_404(id)
    estado = request.form.get('estado')
    if estado in dict(ESTADOS_INTERESADO):
        i.estado = estado
        db.session.commit()
    if estado == 'alumno':
        # Abre el alta con los datos ya cargados
        return redirect(url_for('nuevo_alumno', nombre=i.nombre, telefono=i.telefono or ''))
    return redirect(url_for('interesados'))

@app.route('/interesado/<int:id>/eliminar', methods=['POST'])
@login_required
def eliminar_interesado(id):
    if current_user.role != 'admin':
        flash('Solo un administrador puede hacer esto', 'danger')
        return redirect(url_for('interesados'))
    db.session.delete(Interesado.query.get_or_404(id))
    db.session.commit()
    flash('Interesado eliminado', 'success')
    return redirect(url_for('interesados'))

# ====================== USUARIOS (SOLO ADMIN) ======================

@app.route('/usuarios')
@login_required
def usuarios():
    if current_user.role != 'admin':
        flash('No tenés permisos para acceder a esta sección', 'danger')
        return redirect(url_for('index'))

    todos_usuarios = User.query.order_by(User.username).all()
    return render_template('usuarios.html', usuarios=todos_usuarios)

@app.route('/usuario/nuevo', methods=['POST'])
@login_required
def nuevo_usuario():
    if current_user.role != 'admin':
        flash('No tenés permisos para esta acción', 'danger')
        return redirect(url_for('index'))

    username = (request.form.get('username') or '').strip()
    password = request.form.get('password') or ''
    role = 'admin' if request.form.get('role') == 'admin' else 'operador'

    if not username or len(password) < 10:
        flash('Usuario obligatorio y contraseña de al menos 10 caracteres', 'danger')
    elif User.query.filter_by(username=username).first():
        flash('Ese nombre de usuario ya existe', 'danger')
    else:
        db.session.add(User(username=username, password=generate_password_hash(password), role=role))
        db.session.commit()
        registrar_evento('usuario_creado', f'{username} ({role})')
        flash('Usuario creado', 'success')

    return redirect(url_for('usuarios'))

@app.route('/usuario/reset_password/<int:id>', methods=['POST'])
@login_required
def reset_password(id):
    if current_user.role != 'admin':
        flash('No tenés permisos para esta acción', 'danger')
        return redirect(url_for('index'))

    usuario = User.query.get_or_404(id)
    temporal = secrets.token_urlsafe(9)
    usuario.password = generate_password_hash(temporal)
    cerrar_todas_las_sesiones(usuario)
    # Si perdió el celular, el reset también le quita la verificación en dos pasos
    usuario.totp_secret = None
    usuario.intentos_fallidos = 0
    usuario.bloqueado_hasta = None
    db.session.commit()
    registrar_evento('clave_reseteada', usuario.username)
    flash(f'Contraseña temporal de {usuario.username}: {temporal} (sin verificación en dos pasos hasta que la vuelva a activar)', 'fijo')
    return redirect(url_for('usuarios'))

@app.route('/usuario/eliminar/<int:id>', methods=['POST'])
@login_required
def eliminar_usuario(id):
    if current_user.role != 'admin':
        flash('No tenés permisos para esta acción', 'danger')
        return redirect(url_for('index'))

    if id == current_user.id:
        flash('No podés eliminarte a vos mismo', 'danger')
        return redirect(url_for('usuarios'))

    usuario = User.query.get_or_404(id)
    db.session.delete(usuario)
    db.session.commit()
    registrar_evento('usuario_eliminado', usuario.username)
    flash('Usuario eliminado', 'success')
    return redirect(url_for('usuarios'))

# ====================== MANEJADOR PARA VERCEL ======================
application = app

# ====================== EJECUCIÓN LOCAL ======================
if __name__ == '__main__':
    app.run(debug=True)
