from flask_sqlalchemy import SQLAlchemy
from flask_login import UserMixin
from datetime import datetime, date

db = SQLAlchemy()

class User(UserMixin, db.Model):
    __tablename__ = 'users'
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), unique=True, nullable=False)
    password = db.Column(db.String(200), nullable=False)
    role = db.Column(db.String(20), default='operador')
    totp_secret = db.Column(db.String(32))  # 2FA activo si tiene valor
    intentos_fallidos = db.Column(db.Integer, default=0)
    bloqueado_hasta = db.Column(db.DateTime)
    session_version = db.Column(db.Integer, default=0)  # al subirla se cierran todas las sesiones abiertas
    ultimo_totp = db.Column(db.Integer)
    menu = db.Column(db.String(300))  # orden del menú lateral; un '-' adelante = oculto (ej.: 'inicio,alumnos,-tienda')  # último paso TOTP usado, para no aceptar el mismo código dos veces
    ventas = db.relationship('Venta', backref='usuario', lazy=True)

class EventoSeguridad(db.Model):
    """Registro de actividad: ingresos, intentos fallidos, sondeos y acciones sensibles."""
    __tablename__ = 'eventos_seguridad'
    id = db.Column(db.Integer, primary_key=True)
    fecha = db.Column(db.DateTime, default=datetime.now, index=True)
    tipo = db.Column(db.String(30), index=True)
    ip = db.Column(db.String(64), index=True)
    usuario = db.Column(db.String(50))
    detalle = db.Column(db.String(300))

class Plan(db.Model):
    """Plan con precio fijo; al cambiar el precio se actualiza la cuota de los alumnos del plan."""
    __tablename__ = 'planes'
    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(50), unique=True, nullable=False)
    precio = db.Column(db.Float, default=0)

class Interesado(db.Model):
    """Persona que pidió la clase gratis (desde la web o cargada a mano) y todavía no es alumno."""
    __tablename__ = 'interesados'
    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(100), nullable=False)
    telefono = db.Column(db.String(30))
    mensaje = db.Column(db.String(300))
    origen = db.Column(db.String(20), default='web')      # web, manual
    estado = db.Column(db.String(20), default='nuevo')    # nuevo, contactado, prueba, alumno, perdido
    fecha = db.Column(db.DateTime, default=datetime.now, index=True)

class Alumno(db.Model):
    __tablename__ = 'alumnos'
    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(100), nullable=False)
    dni = db.Column(db.String(20), unique=True, nullable=False)
    telefono = db.Column(db.String(20))
    contacto_emergencia = db.Column(db.String(100))
    telefono_emergencia = db.Column(db.String(20))
    fecha_inicio = db.Column(db.Date, default=date.today)
    fecha_vencimiento = db.Column(db.Date)
    ultimo_pago = db.Column(db.Date)
    tipo_clase = db.Column(db.String(50))
    valor_cuota = db.Column(db.Float, default=15000.0)
    forma_pago = db.Column(db.String(50))
    morosidad = db.Column(db.Boolean, default=False)
    activo = db.Column(db.Boolean, default=True)
    estado = db.Column(db.String(20), default='activo')  # activo, pausado, inactivo
    fecha_pausa = db.Column(db.Date)
    motivo_pausa = db.Column(db.String(200))
    fecha_baja = db.Column(db.Date)
    motivo_baja = db.Column(db.String(200))
    notas = db.Column(db.Text)
    fecha_nacimiento = db.Column(db.Date)
    asistencia = db.Column(db.Integer, default=0)
    clases_totales = db.Column(db.Integer, default=0)
    clases_restantes = db.Column(db.Integer, default=0)

    asistencias = db.relationship('AsistenciaClase', backref='alumno_rel', lazy=True, cascade="all, delete-orphan")
    pagos = db.relationship('Pago', backref='alumno_rel', lazy=True, cascade="all, delete-orphan", order_by='Pago.fecha.desc()')

    @property
    def vencido(self):
        """Deuda calculada por fecha de vencimiento (no depende de un flag manual)"""
        return self.fecha_vencimiento is not None and self.fecha_vencimiento < date.today()

    def asistencias_desde(self, desde):
        return len([a for a in self.asistencias if a.fecha >= desde])

class Pago(db.Model):
    __tablename__ = 'pagos'
    id = db.Column(db.Integer, primary_key=True)
    alumno_id = db.Column(db.Integer, db.ForeignKey('alumnos.id'), nullable=False)
    monto = db.Column(db.Float, nullable=False)
    metodo = db.Column(db.String(30), default='Efectivo')
    fecha = db.Column(db.Date, default=date.today, index=True)
    periodo_hasta = db.Column(db.Date)
    creado = db.Column(db.DateTime, default=datetime.now)  # hora exacta, para ordenar los movimientos
    usuario_id = db.Column(db.Integer, db.ForeignKey('users.id'))

class Clase(db.Model):
    __tablename__ = 'clases'
    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(100), nullable=False)
    dia = db.Column(db.String(20))
    hora = db.Column(db.String(10))
    capacidad = db.Column(db.Integer, default=20)
    asistencias = db.relationship('AsistenciaClase', backref='clase_rel', lazy=True, cascade="all, delete-orphan")

    @property
    def asistentes_hoy(self):
        """Calcula cuántos alumnos asistieron a esta clase el día de hoy"""
        return len([a for a in self.asistencias if a.fecha == date.today()])

class AsistenciaClase(db.Model):
    __tablename__ = 'asistencia_clases'
    id = db.Column(db.Integer, primary_key=True)
    alumno_id = db.Column(db.Integer, db.ForeignKey('alumnos.id'), nullable=False)
    clase_id = db.Column(db.Integer, db.ForeignKey('clases.id'), nullable=False)
    fecha = db.Column(db.Date, default=date.today)

class Producto(db.Model):
    __tablename__ = 'productos'
    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(100), nullable=False)
    precio = db.Column(db.Float, nullable=False)
    stock = db.Column(db.Integer, default=0)
    descripcion = db.Column(db.String(200))
    publicado = db.Column(db.Boolean, default=True)  # se muestra en la tienda de la web
    categoria = db.Column(db.String(30), default='Equipamiento')
    rapido = db.Column(db.Boolean, default=False)
    precio_web = db.Column(db.Boolean, default=True)  # mostrar el precio en la tienda de la web  # aparece como botón de venta rápida en Inicio
    ventas = db.relationship('Venta', backref='producto_rel', lazy=True)

class Venta(db.Model):
    __tablename__ = 'ventas'
    id = db.Column(db.Integer, primary_key=True)
    producto_id = db.Column(db.Integer, db.ForeignKey('productos.id'))
    producto_nombre = db.Column(db.String(100))
    monto = db.Column(db.Float, nullable=False)
    cantidad = db.Column(db.Integer, default=1)
    fecha = db.Column(db.DateTime, default=datetime.now)
    usuario_id = db.Column(db.Integer, db.ForeignKey('users.id'))
    alumno_id = db.Column(db.Integer, db.ForeignKey('alumnos.id'))  # a quién se le vendió (opcional)
    metodo = db.Column(db.String(30), default='Efectivo')
    alumno = db.relationship('Alumno')
