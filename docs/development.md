# Desarrollo y medición

[Volver al README](../README.md)

## Entorno y comprobaciones

Usa Python 3.12 y `uv`. Instala o sincroniza dependencias cuando sea necesario:

```bash
uv sync --dev
source .venv/bin/activate
uv run ruff check .
uv run pytest -n auto
```

Las pruebas de integración visual necesitan Chromium:

```bash
uv run playwright install --with-deps chromium
uv run pytest tests/test_browser_lyrics.py tests/test_render_graphics_runtime.py -q
```

El [mapa de pruebas y límites](testing.md) distingue integración real de fronteras simuladas.

Las reglas de Ruff y las dependencias locales están en [pyproject.toml](../pyproject.toml).
Las dependencias remotas están en [colab/requirements.txt](../colab/requirements.txt).

La suite cubre composición real con FFmpeg y Chromium, además de fallos simulados de red,
cancelaciones y cierre de sesiones. Las pruebas de orquestación sustituyen los comandos Colab;
no necesitan una GPU remota. Las comprobaciones específicas de Switzer se omiten cuando la
fuente no está disponible en la caché local. No hacen falta pruebas nuevas para eliminar un
comentario redundante: reserva las regresiones para comportamientos y errores reproducibles.

## Organización

| Ruta | Responsabilidad |
| --- | --- |
| `src/karaoke_app/cli.py` | Comandos y coordinación de sesiones y artefactos. |
| `src/karaoke_app/rendering.py` | Entradas validadas, subtítulos y bundle compartidos por CLI y notebook. |
| `src/karaoke_app/` | Servicios de letras, configuración y render local. |
| `project_editor.py`, `visual_config.py` | Menú por secciones y resolución de opciones. |
| `job_document.py` | Validación del estado interno actual, sin migración de esquemas. |
| `song_identity.py` | Identidad musical y precedencia de metadatos, sin descargas ni inferencia. |
| `colab/karaoke_job.py` | Preparación y composición remotas. |
| `colab/karaoke_launch.py` | Entorno CUDA y lanzamiento en proceso aislado. |
| `src/karaoke_app/resources.py` | Recursos inmutables del checkout/wheel y raíz de datos local. |
| `src/karaoke_app/notebook.py` | Configuración y ejecución dentro de un runtime existente. |
| `src/karaoke_app/notebook_runner.py` | Adaptador JSON entre controles y entorno aislado del motor. |
| `notebooks/generate_video.ipynb` | Controles de Colab, revisión, reproducción y descargas. |
| `scripts/build_notebook.py` | Genera y verifica el único wheel junto al cuaderno; fija versión y SHA-256. |
| `src/karaoke_app/assets/` | Motor visual, fuentes y licencias. |
| `tests/` | Pruebas unitarias e integración. |

El wheel incluye los scripts de `colab/` como `karaoke_app/runtime/`, sin duplicar sus
fuentes. Los logos personales son archivos locales opcionales y no se distribuyen.
La única entrega está en `notebooks/`: un cuaderno editable y un wheel generado.
Usa `uv run python scripts/build_notebook.py` y `uv run python scripts/build_notebook.py --check`;
no copies el cuaderno a `dist/` ni construyas entregas por separado con `uv build`.
`resources.py` separa los recursos de paquete de los
datos editables del usuario. `KARAOKE_RUNTIME_DIR` permite ejecutar el pipeline fuera de
`/content`; la CLI remota mantiene ese valor predeterminado. El notebook construye la
solicitud y utiliza el mismo lanzador/pipeline, sin gestionar sesiones. La resolución de
render y el empaquetado ya no pertenecen a la CLI: `rendering.py` los comparte con el
notebook. Los controles del notebook no importan la CLI ni instalan paquetes sobre el
entorno Python del proveedor.

La modularización es incremental: inferencia y composición siguen en `colab/karaoke_job.py`.
La identidad musical se resuelve en `song_identity.py`, tanto desde el wheel como desde
el bundle enviado por la CLI. Se conservan las reglas de precedencia y los mensajes.
No se cambia el algoritmo de alineación solo para dividir archivos. Las fronteras de
configuración, recursos, preparación de render y lanzamiento tienen comprobaciones enfocadas.
Consulta [notebook y paquete portable](notebooks.md) para instalación y límites de validación.

El workflow [Checks](../.github/workflows/checks.yml) instala el entorno con el lockfile,
comprueba Ruff, ejecuta la suite local y construye los paquetes. No accede a cuentas Colab,
credenciales ni canciones privadas. La validación acústica de modelos debe realizarse aparte
con audio autorizado y referencias revisadas.

## Rendimiento

Cada operación guarda `performance.json`. `client_elapsed_seconds` mide el flujo del cliente,
incluidas transferencias y cierre; `gpu_requested` indica la GPU solicitada, no la asignada.
Los tiempos de etapas concurrentes no se suman para obtener el total.

El render captura Braccato en Chromium y envía PNGs al compositor FFmpeg.
Usa captura PNG directa por CDP para evitar la preparación de Playwright en cada
fotograma. Si no está disponible o falla, vuelve a la captura de Playwright sin
saltar fotogramas. El informe apunta el método inicial en `capture_backend` y
marca `capture_fallback` si cambia a mitad del render.
Reutiliza capturas vacías sin eliminar fotogramas. `draw_seconds`, `screenshot_seconds`,
`captured_frames` y `reused_blank_frames` permiten distinguir dibujo y captura;
`pipe_seconds` incluye espera por FFmpeg. NVENC se comprueba una vez por render y tiene respaldo
libx264; si falla durante el render, la captura se reinicia desde el principio.

Con `--mode both`, karaoke y lyrics se codifican a la vez, cada uno con su propio Chromium y
FFmpeg. La captura de cada modo sigue siendo secuencial: el estado de Braccato depende de los
fotogramas anteriores, por eso no se reparte un mismo modo entre varias páginas. Si un modo
falla, el otro se detiene en su siguiente fotograma y se informa el primer error.

La máscara de desvanecimiento de los bordes solo se compone cuando alguna línea visible
(más un margen para brillo, desenfoque y movimiento de palabras) puede alcanzar sus bandas.
Fuera de ellas la máscara no cambia ningún píxel y omitirla ahorra un pase de composición
de pantalla completa; las páginas cortas del modo lyrics son las que más lo aprovechan.

Los fondos procedurales dibujan varios fotogramas en hilos y mantienen el orden. El grano del
fondo cósmico se aplica con una tabla de 256 × 256 por canal calculada con la misma fórmula,
por lo que los bytes del video no cambian.

Para comparar cambios, utiliza la misma canción, resolución, fps, modo y hardware.
Distingue mediciones locales de Colab y separa inferencia, captura, empaquetado y transferencias.
Las pruebas con dobles de red o modelos GPU no miden velocidad ni precisión de inferencia real.
Guarda resultados de experimentos en reportes, sin convertirlos en instrucciones del README.

## Comparar alineaciones

El comparador no modifica los archivos de entrada:

```bash
uv run python -m karaoke_app.alignment_benchmark \
  RUTA_REFERENCIA.lyricsfile.yaml outputs/JOB_ID/lyrics.lyricsfile.yaml \
  --output reports/comparison.json
```

Para una corrida sin referencia externa, prepara el audio con `--no-lrclib` y entrega la
referencia solo al comparador. Usa la misma edición y el mismo inicio del audio.

El reporte separa voz principal y todas las voces, cuenta ediciones de tokens y mide desvíos
de inicio y fin en coincidencias textuales. Incluye cobertura y los mayores desvíos.
No corrige automáticamente un desfase global. Sílabas, contracciones, estribillos repetidos y
voces simultáneas pueden distorsionar la comparación: `token_error_rate` no equivale directamente
a WER lingüístico ni a precisión acústica. Las etiquetas de voz no se califican como identidades.
