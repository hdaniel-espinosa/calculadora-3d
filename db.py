"""Capa de datos del cotizador: base de datos en la nube + respaldo local.

La app pasa de un modo a otro automáticamente:

- **Base de datos** (Postgres/Supabase): si el secreto ``connections.db`` está configurado
  y la base responde, la configuración, los materiales y el historial se guardan ahí y
  quedan compartidos entre todos los que usen la app.
- **Respaldo local**: si la base de datos no está disponible (o nunca se configuró), la app
  sigue funcionando con una copia local en ``data/local_store.json`` que mantiene la última
  configuración usada.

Cada escritura se guarda primero en el respaldo local y, si hay conexión, se sube a la base
de datos en ese momento. Si la base estaba caída, lo guardado queda pendiente y se sube
automáticamente en la próxima sincronización (los cambios locales mandan sobre lo que haya
en la base de datos cuando vuelva la conexión).
"""

import json
import os
import sys
import threading
import time
import traceback
import uuid
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import streamlit as st
from sqlalchemy import (
    Column,
    DateTime,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
    delete,
    func,
    insert,
    select,
    update,
)

DEFAULT_CONFIG = {
    "peso_rollo": 1000,
    "costo_electricidad": 2.8,
    "consumo_a1": 0.1,
    "desgaste_por_hora": 6,
    "mano_obra_por_hora": 180,
    "empaque_basico": 8,
    "tasa_fallos": 5,
    "margen_ganancia": 40,
    "comision_ml": 16,
    "redondeo": 10,
}

DEFAULT_MATERIALES = [
    {"nombre": "PLA Pro", "precio_rollo": 279},
    {"nombre": "PLA Matte", "precio_rollo": 289},
]

COLUMNAS_COTIZACION = [
    "fecha",
    "modelo",
    "material",
    "cliente",
    "cantidad",
    "costo_total",
    "precio_total",
    "ganancia_total",
]

metadata = MetaData()

materiales_t = Table(
    "materiales",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("nombre", String, unique=True, nullable=False),
    Column("precio_rollo", Numeric, nullable=False),
)

configuracion_t = Table(
    "configuracion",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("peso_rollo", Numeric, nullable=False),
    Column("costo_electricidad", Numeric, nullable=False),
    Column("consumo_a1", Numeric, nullable=False),
    Column("desgaste_por_hora", Numeric, nullable=False),
    Column("mano_obra_por_hora", Numeric, nullable=False),
    Column("empaque_basico", Numeric, nullable=False),
    Column("tasa_fallos", Numeric, nullable=False),
    Column("margen_ganancia", Numeric, nullable=False),
    Column("comision_ml", Numeric, nullable=False),
    Column("redondeo", Numeric, nullable=False),
)

cotizaciones_t = Table(
    "cotizaciones",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("fecha", DateTime, server_default=func.now(), nullable=False),
    Column("modelo", String),
    Column("material", String),
    Column("cliente", String),
    Column("cantidad", Integer, nullable=False),
    Column("costo_total", Numeric, nullable=False),
    Column("precio_total", Numeric, nullable=False),
    Column("ganancia_total", Numeric, nullable=False),
)

DATA_DIR = Path(__file__).resolve().parent / "data"
STORE_PATH = DATA_DIR / "local_store.json"

REINTENTO_SEGUNDOS = 45  # cada cuánto se reintenta la conexión a la base de datos
LIMITE_ESPEJO_HISTORIAL = 500  # cuántas cotizaciones guarda el respaldo local

FORMATO_FECHA = "%Y-%m-%d %H:%M:%S"

_bloqueo = threading.Lock()


# ---------------------------------------------------------------------------
# Respaldo local (archivo JSON)
# ---------------------------------------------------------------------------


def _store_vacio():
    return {
        "config": dict(DEFAULT_CONFIG),
        "materiales": [dict(m) for m in DEFAULT_MATERIALES],
        "historial": [],
        "pendientes": [],  # cotizaciones guardadas sin conexión, aún no subidas
        "borrados_pendientes": [],  # ids (de la base de datos) por borrar
        "config_pendiente": False,  # la config local cambió y hay que subirla
        "materiales_pendientes": False,  # los materiales locales cambiaron y hay que subirlos
        "historial_limpiado": False,  # se borró todo el historial sin conexión
        "contador_local": 0,  # genera ids locales (negativos) para lo pendiente
        "ultima_sincronizacion": None,
    }


def _cargar_store():
    try:
        datos = json.loads(STORE_PATH.read_text(encoding="utf-8"))
        if not isinstance(datos, dict):
            datos = {}
    except Exception:
        datos = {}

    store = _store_vacio()
    store.update({k: v for k, v in datos.items() if k in store})

    config = dict(DEFAULT_CONFIG)
    config.update(store.get("config") or {})
    store["config"] = config
    store["materiales"] = store.get("materiales") or [dict(m) for m in DEFAULT_MATERIALES]
    for clave in ("historial", "pendientes", "borrados_pendientes"):
        if not isinstance(store.get(clave), list):
            store[clave] = []
    return store


def _guardar_store(store):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temporal = STORE_PATH.with_name(STORE_PATH.name + ".tmp")
    temporal.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporal, STORE_PATH)


def _a_jsonable(valor):
    if isinstance(valor, Decimal):
        return float(valor)
    if isinstance(valor, datetime):
        return valor.strftime(FORMATO_FECHA)
    if isinstance(valor, date):
        return valor.isoformat()
    return valor


def _fila_a_dict(fila):
    return {k: _a_jsonable(v) for k, v in dict(fila).items()}


def _a_fecha(valor):
    if isinstance(valor, datetime):
        return valor
    try:
        return datetime.strptime(str(valor), FORMATO_FECHA)
    except ValueError:
        try:
            return datetime.fromisoformat(str(valor))
        except ValueError:
            return datetime.now()


def _materiales_limpios(materiales):
    return [
        {"nombre": str(m["nombre"]).strip(), "precio_rollo": float(m["precio_rollo"] or 0)}
        for m in materiales
        if str(m.get("nombre") or "").strip()
    ]


# ---------------------------------------------------------------------------
# Conexión a la base de datos
# ---------------------------------------------------------------------------


@st.cache_resource(show_spinner=False)
def _estado():
    return {"conn": None, "error": None, "ultimo_intento": 0.0}


def _marcar_offline(error):
    estado = _estado()
    estado["conn"] = None
    estado["error"] = error
    estado["ultimo_intento"] = time.time()


def _avisar(mensaje):
    # sirve para ver el detalle real en los logs de Streamlit Cloud ("Manage app"),
    # donde los mensajes de error de la app aparecen censurados
    print(f"[db] {mensaje}", file=sys.stderr, flush=True)


def _conectar():
    estado = _estado()
    if estado["conn"] is not None:
        return estado["conn"]

    ahora = time.time()
    if estado["ultimo_intento"] and ahora - estado["ultimo_intento"] < REINTENTO_SEGUNDOS:
        return None  # la última intentona falló hace poco: no martillar la base

    estado["ultimo_intento"] = ahora
    try:
        conn = st.connection("db", type="sql")
        metadata.create_all(conn.engine)
        with conn.session as s:
            if s.execute(select(configuracion_t)).first() is None:
                s.execute(insert(configuracion_t).values(id=1, **DEFAULT_CONFIG))
            if s.execute(select(materiales_t)).first() is None:
                s.execute(insert(materiales_t), DEFAULT_MATERIALES)
            s.commit()
    except Exception as e:
        estado["conn"] = None
        estado["error"] = f"{type(e).__name__}: {e}".replace("\n", " ")[:500]
        _avisar(f"sin conexion, se usa el respaldo local -> {estado['error']}")
        _avisar(traceback.format_exc(limit=4))
        return None

    estado["conn"] = conn
    estado["error"] = None
    return conn


# ---------------------------------------------------------------------------
# Sincronización local <-> base de datos
# ---------------------------------------------------------------------------


def _insertar_cotizacion(sesion, valores):
    stmt = insert(cotizaciones_t).values(**valores)
    try:
        return sesion.execute(stmt.returning(cotizaciones_t.c.id)).scalar_one()
    except Exception:
        # drivers sin soporte de RETURNING: insertamos y buscamos el último id
        sesion.execute(insert(cotizaciones_t).values(**valores))
        return sesion.execute(select(func.max(cotizaciones_t.c.id))).scalar_one()


def _sync(conn, store):
    hay_cambios = any(
        [
            store["historial_limpiado"],
            store["pendientes"],
            store["borrados_pendientes"],
            store["config_pendiente"],
            store["materiales_pendientes"],
        ]
    )

    if hay_cambios:
        with conn.session as s:
            if store["historial_limpiado"]:
                s.execute(delete(cotizaciones_t))
                store["historial"] = []
                store["borrados_pendientes"] = []
                store["historial_limpiado"] = False

            for registro in store["pendientes"]:
                valores = {k: registro[k] for k in COLUMNAS_COTIZACION}
                nuevo_id = _insertar_cotizacion(s, {**valores, "fecha": _a_fecha(valores["fecha"])})
                store["historial"].append({**valores, "id": nuevo_id})
            store["pendientes"] = []

            for cot_id in store["borrados_pendientes"]:
                s.execute(delete(cotizaciones_t).where(cotizaciones_t.c.id == cot_id))
            store["borrados_pendientes"] = []

            if store["config_pendiente"]:
                campos = {k: store["config"].get(k, DEFAULT_CONFIG[k]) for k in DEFAULT_CONFIG}
                s.execute(update(configuracion_t).where(configuracion_t.c.id == 1).values(**campos))
                store["config_pendiente"] = False

            if store["materiales_pendientes"]:
                s.execute(delete(materiales_t))
                limpio = _materiales_limpios(store["materiales"])
                if limpio:
                    s.execute(insert(materiales_t), limpio)
                store["materiales_pendientes"] = False

            s.commit()

    # bajar lo último que quedó guardado en la base de datos
    with conn.session as s:
        fila = s.execute(select(configuracion_t).where(configuracion_t.c.id == 1)).mappings().first()
        if fila:
            store["config"] = {k: _a_jsonable(fila[k]) for k in DEFAULT_CONFIG if k in fila}

        filas = s.execute(select(materiales_t).order_by(materiales_t.c.id)).mappings().all()
        store["materiales"] = [_fila_a_dict(f) for f in filas]

        filas = (
            s.execute(
                select(cotizaciones_t)
                .order_by(cotizaciones_t.c.fecha.desc())
                .limit(LIMITE_ESPEJO_HISTORIAL)
            )
            .mappings()
            .all()
        )
        store["historial"] = [_fila_a_dict(f) for f in filas]

    store["ultima_sincronizacion"] = datetime.now().strftime(FORMATO_FECHA)
    return store


def _sincronizar():
    """Sincroniza si hay conexión y devuelve el store; devuelve None si no hay conexión."""
    conn = _conectar()
    if conn is None:
        return None
    try:
        store = _sync(conn, _cargar_store())
        _guardar_store(store)
        return store
    except Exception as e:
        _marcar_offline(e)
        _avisar(f"error al sincronizar con la base de datos -> {type(e).__name__}: {e}".replace("\n", " ")[:500])
        _avisar(traceback.format_exc(limit=4))
        return None


def _store_actual():
    return _sincronizar() or _cargar_store()


# ---------------------------------------------------------------------------
# API pública (misma que usaba la app con solo la base de datos)
# ---------------------------------------------------------------------------


def get_connection():
    """Devuelve la conexión a la base de datos, o None si no está disponible."""
    return _conectar()


def is_online():
    """True si hay conexión a la base de datos. Nunca lanza: si algo falla, es modo sin conexión."""
    try:
        return _conectar() is not None
    except Exception as e:  # p. ej. una versión de Streamlit más antigua de la esperada
        _estado()["error"] = f"{type(e).__name__}: {e}".replace("\n", " ")[:500]
        _avisar("no se pudo comprobar la conexion -> " + _estado()["error"])
        _avisar(traceback.format_exc(limit=4))
        return False


def _parchear_streamlit():
    """Hace que la app arranque aunque falte algún detalle de la versión de Streamlit.

    Streamlit Community Cloud instala las dependencias en cada redespliegue y, según el
    momento, puede quedar una versión que no reconozca el nombre de conexión del secreto
    (`connections.db`) o que se comporte distinto al crear la conexión. Aquí se rellena ese
    hueco para que la app siga funcionando con el respaldo local en vez de romperse.
    """
    try:
        from streamlit.runtime import secrets as st_secrets

        original = st_secrets.Secrets._parse

        def _parse(self):
            datos = original(self)
            if not isinstance(datos, dict) or "connections" in datos:
                return datos

            # algunas versiones pasan el valor del secreto también a la sección raíz
            if isinstance(datos.get("db"), dict):
                return {**datos, "connections": {"db": datos["db"]}}

            # y otras directamente usan "url"/"type" en la raíz
            if isinstance(datos.get("url"), str):
                conexion = {"url": datos["url"]}
                if isinstance(datos.get("type"), str):
                    conexion["type"] = datos["type"]
                return {**datos, "connections": {"db": conexion}}

            return datos

        st_secrets.Secrets._parse = _parse
    except Exception:
        pass

    if getattr(st, "connection", None):
        return

    try:
        from streamlit.connections import SQLConnection

        def connection(name, type=None, **kwargs):
            if type not in (None, "sql"):
                raise ValueError(f"Tipo de conexión no soportado: {type!r}")
            conn = st.cache_resource(show_spinner=False)(lambda: SQLConnection(name, **kwargs))()
            conn.connect()
            return conn

        st.connection = connection
    except Exception:
        pass


_parchear_streamlit()


def error_conexion():
    return _estado()["error"]


def destino():
    """Describe a dónde se guardan los datos ahora mismo."""
    return "la base de datos" if is_online() else "el respaldo local (sin conexión)"


def load_config():
    return _store_actual()["config"]


def save_config(cfg):
    with _bloqueo:
        store = _cargar_store()
        store["config"] = {k: cfg.get(k, store["config"].get(k, DEFAULT_CONFIG[k])) for k in DEFAULT_CONFIG}
        store["config_pendiente"] = True
        _guardar_store(store)
    _sincronizar()


def load_materiales():
    return _store_actual()["materiales"]


def save_materiales(materiales):
    limpio = _materiales_limpios(materiales)
    with _bloqueo:
        store = _cargar_store()
        store["materiales"] = limpio
        store["materiales_pendientes"] = True
        _guardar_store(store)
    _sincronizar()


def save_cotizacion(record):
    registro = {k: record.get(k) for k in COLUMNAS_COTIZACION}
    registro["fecha"] = datetime.now().strftime(FORMATO_FECHA)
    registro["uid"] = uuid.uuid4().hex
    with _bloqueo:
        store = _cargar_store()
        store["contador_local"] = int(store.get("contador_local") or 0) + 1
        registro["local_id"] = -store["contador_local"]  # id local (negativo) hasta que se suba
        store["pendientes"].append(registro)
        _guardar_store(store)
    _sincronizar()


def load_historial(limit=200):
    store = _store_actual()
    filas = list(store["historial"])
    # lo guardado sin conexión todavía no está en la base de datos: se muestra con id local
    pendientes = [
        {**{k: r.get(k) for k in COLUMNAS_COTIZACION}, "id": r.get("local_id", -1)}
        for r in store["pendientes"]
    ]
    filas = pendientes + filas
    filas.sort(key=lambda f: str(f.get("fecha") or ""), reverse=True)
    return filas[:limit]


def clear_historial():
    with _bloqueo:
        store = _cargar_store()
        store["historial"] = []
        store["pendientes"] = []
        store["borrados_pendientes"] = []
        store["historial_limpiado"] = True
        _guardar_store(store)
    _sincronizar()


def delete_cotizacion(cotizacion_id):
    with _bloqueo:
        store = _cargar_store()
        store["historial"] = [h for h in store["historial"] if h.get("id") != cotizacion_id]
        if cotizacion_id < 0:
            store["pendientes"] = [p for p in store["pendientes"] if p.get("local_id") != cotizacion_id]
        elif cotizacion_id not in store["borrados_pendientes"]:
            store["borrados_pendientes"].append(cotizacion_id)
        _guardar_store(store)
    _sincronizar()
