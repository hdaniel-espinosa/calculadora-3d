# Cotizador de Impresión 3D

App en [Streamlit](https://streamlit.io) para generar cotizaciones de impresión 3D (pensada para una Bambu Lab A1). La configuración de costos y el historial de cotizaciones se guardan en una **base de datos Postgres** (recomendado: [Supabase](https://supabase.com), plan gratuito) y, si la base no está disponible, la app **sigue funcionando sin conexión** con un respaldo local que mantiene la última configuración usada.

**App en vivo:** https://calculadora-3d-impresion.streamlit.app/
**Repositorio:** https://github.com/hdaniel-espinosa/calculadora-3d

## Cómo calcula el precio

1. **Costo material unitario** = (peso pieza + purga AMS) × precio del rollo ÷ peso del rollo
2. **Electricidad unitaria** = horas de impresión × consumo (kW) × costo por kWh
3. **Desgaste unitario** = horas de impresión × desgaste por hora
4. **Mano de obra unitaria** = (minutos de postproceso ÷ 60) × costo de mano de obra por hora
5. **Ajuste por tasa de fallos** = (material + electricidad + desgaste + mano de obra) × % de fallos
6. **Costo total unitario** = subtotal + ajuste por fallos + empaque
7. **Precio sugerido** = costo total × (1 + margen de ganancia)
8. **Precio Mercado Libre** = precio sugerido ÷ (1 − comisión de Mercado Libre)
9. **Precio final** = el anterior según la plataforma elegida, redondeado hacia arriba al múltiplo configurado (por defecto $10)
10. Los totales del pedido multiplican por la **cantidad**.

Todos estos parámetros se ajustan desde el panel **⚙ Configuración de costos** dentro de la app, y quedan guardados en la base de datos (o en el respaldo local si no hay conexión) para la próxima vez que la abras (o para cualquier otra persona que la use).

## Varias placas y material por placa

Cuando cargas un archivo laminado de Bambu Studio (`.gcode` o `.gcode.3mf`) que tiene **más de una placa**, la app muestra un resumen con todas las placas y te deja elegir el **material de cada una por separado** en la columna **Material** de la tabla:

- Cada placa puede usar un material distinto (por ejemplo, PLA en una y PETG en otra).
- El **precio unitario** de cada placa y el **precio total** se recalculan con el material elegido, y se muestra un desglose de gramos por tipo de material.
- La elección se mantiene al cambiar de placa, al ajustar el formulario o al recargar la página; se reinicia al subir un archivo nuevo.
- Al elegir una placa para cargarla en el formulario (radio **Elige qué placa cargar**), el selector principal de **Material** se abre con el material asignado a esa placa, y si lo cambias ahí también se actualiza en el resumen.
- Para archivos de **una sola placa** se sigue usando únicamente el selector principal de material.

## Modo sin conexión

La app **no necesita que la base de datos esté siempre conectada**. Detrás de `db.py` hay dos modos que se alternan automáticamente:

- **Con conexión**: la configuración, los materiales y el historial se guardan en Postgres y quedan compartidos entre todos los que usen la app (como siempre).
- **Sin conexión** (base caída, sin internet o sin secreto configurado): la app sigue funcionando normalmente usando un respaldo local en `data/local_store.json`, que arranca con la **última configuración usada**. En la parte superior aparece un aviso 📴 indicando que estás en modo local.

Cómo se comporta cada operación:

- **Guardar configuración / materiales**: se guarda primero en el respaldo local y, si hay conexión, se sube a la base de datos en ese momento. Si la base estaba caída, queda marcado como pendiente.
- **Guardar cotizaciones**: igual — si no hay conexión quedan en el respaldo local (en el historial local se ven con un id negativo) y se suben después.
- **Al volver la conexión**: la app reintenta sola (cada ~45 segundos, sin necesidad de reiniciar nada) y sincroniza todo lo pendiente hacia la base de datos. **Los cambios hechos sin conexión son los que prevalecen** (por ejemplo, si editaste la configuración con la base caída, esa versión es la que se sube).
- **Borrar cotizaciones o historial sin conexión**: también queda pendiente y se aplica cuando vuelva la conexión.

El respaldo local es un archivo JSON ( `data/local_store.json`, ignorado por git) — si quieres, puedes inspeccionarlo o editarlos a mano con la app apagada.

## Estructura

```
streamlit_app.py           interfaz y lógica de cálculo
db.py                       acceso a datos: base de datos + respaldo local en JSON
data/local_store.json       respaldo local (se crea solo, no se sube a git)
requirements.txt            dependencias
.streamlit/secrets.toml.example   formato del secreto de conexión a la base de datos
```

## Base de datos

Se usan tres tablas, creadas automáticamente por la app la primera vez que corre (al conectarse, `db.get_connection()` llama a `metadata.create_all`, no hay que ejecutar SQL a mano):

- `configuracion` — una sola fila con los parámetros generales (peso de rollo, costo eléctrico, mano de obra, margen, comisión, tasa de fallos, redondeo, etc.)
- `materiales` — nombre y precio por rollo de cada material.
- `cotizaciones` — historial de cotizaciones guardadas (fecha, modelo, material, cliente, cantidad, costo, venta, ganancia).

### Configurar la base de datos (Supabase, gratis)

1. Crea una cuenta/proyecto en https://supabase.com (puedes entrar con tu cuenta de GitHub).
2. En el proyecto: **Project Settings → Database → Connection string → URI** — copia la cadena de conexión (modo "Session pooler" recomendado para apps serverless).
3. En Streamlit Cloud: tu app → **⋮ → Settings → Secrets**, y pega (nota el `+psycopg` después de `postgresql`, usamos el driver psycopg v3):
   ```toml
   [connections.db]
   url = "postgresql+psycopg://postgres:<tu-password>@<host>:5432/postgres"
   ```
4. Guarda. La app se reinicia sola y crea las tablas automáticamente en el primer request.

> Si ya tenías configurado el secreto con `postgresql://` (sin `+psycopg`) y la app muestra el error `No module named 'psycopg2'`, es por esto: Streamlit Cloud pasó a Python 3.14 y el driver anterior (`psycopg2-binary`) todavía no tiene wheels estables para esa versión. Edita el secreto para agregar `+psycopg` justo después de `postgresql` (todo lo demás igual) y guarda de nuevo.

Para correr localmente, copia `.streamlit/secrets.toml.example` a `.streamlit/secrets.toml` y complétalo con tus datos (ese archivo está en `.gitignore`, nunca se sube al repositorio).

## Uso local

```bash
pip install -r requirements.txt
streamlit run streamlit_app.py
```

Puede correr **sin ninguna base de datos configurada**: arranca en modo local con el respaldo en `data/local_store.json` y carga la última configuración usada. Si más adelante configuras el secreto de la base de datos, los datos locales se suben solos.

## Despliegue

La app ya está conectada a Streamlit Community Cloud: cada `git push` a `main` la vuelve a desplegar automáticamente en 1-2 minutos. Si la app no se usa por un tiempo, Streamlit la "duerme"; el primer visitante después de eso espera unos segundos mientras despierta — es normal.

## Notas

- El plan gratuito de Supabase pausa el proyecto tras ~1 semana sin actividad; basta con abrir el dashboard de Supabase para reactivarlo. Mientras tanto, **la app no se rompe**: sigue funcionando en modo local con la última configuración y sincroniza lo pendiente cuando la base vuelve.
- Todas las personas que usan la app comparten la misma configuración e historial (no hay usuarios ni sesiones separadas). Si necesitas historiales por persona o por negocio, habría que agregar autenticación — no incluido en esta versión.
