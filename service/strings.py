"""The page's strings: the shared table plus what only the web page needs.

Some shared texts describe the desktop app and are false here, so they are overridden.
"""

from __future__ import annotations

from typing import Any

from metadata_enricher.ui_shared.translations import (
    DEFAULT_LANGUAGE,
    LANGUAGES,
    TRANSLATIONS,
    Translate,
    translate,
)

SERVICE_STRINGS: dict[str, dict[str, str]] = {
    "es": {
        # -- overrides --
        "settings.intro": (
            "Tu clave de API y tus credenciales ORCID pasan por nuestro servidor para hacer "
            "las llamadas. No se guardan y permanecen solo en esta pestaña del navegador."
        ),
        "agents.intro": (
            "Cada paso del proceso lo realiza un agente. Aquí se muestra cómo se ejecuta con "
            "el modelo elegido en Configuración; no se puede editar."
        ),
        "agents.prompt_readonly": "Instrucciones del agente (solo lectura)",
        # -- only on the page --
        "service.intro": (
            "Genera metadatos sobre recursos utilizando LLMs (usando tu propia clave de API)."
        ),
        "service.tab.about": "Acerca de",
        "service.about.title": "¿Qué es GEMA?",
        "service.about.what": (
            "GEMA usa varios agentes LLM para redactar metadatos de investigación a partir de "
            "una descripción mínima de un recurso: una URL, un título, una descripción o un "
            "DOI."
        ),
        "service.about.formats": "Formatos de salida, con más en camino:",
        "service.about.model.title": "Modelo y clave de API",
        "service.about.model.what": (
            "GEMA está optimizado para DeepSeek V4.1 Flash, que es barato y rápido. Puedes "
            "obtener una clave para usarlo en, entre otros:"
        ),
        "service.about.model.tried": "(probado con GEMA)",
        "service.about.model.deepseek": "(allí el modelo se llama deepseek-flash)",
        "service.about.steps.title": "Cómo usarlo",
        "service.about.steps.key": "En Configuración, elige un proveedor y pega tu clave de API.",
        "service.about.steps.model": (
            "Pulsa Cargar modelos y elige un modelo, o escribe su identificador."
        ),
        "service.about.steps.input": (
            "En Ejecutar, completa el formulario, pega un JSON o sube un archivo .json. Indica "
            "al menos una URL, un título o una descripción."
        ),
        "service.about.steps.run": "Pulsa Ejecutar. Puede tardar un minuto o más.",
        "service.about.steps.download": "Elige un formato de exportación y pulsa Descargar.",
        "service.about.review": (
            "Un modelo puede equivocarse: una persona debe revisar los metadatos antes de "
            "usarlos."
        ),
        "service.about.closing": (
            "Cerrar la pestaña no detiene una ejecución ya iniciada, y puede que igualmente se "
            "cobre a tu clave."
        ),
        "service.about.privacy.title": "Tus claves y tus datos",
        "service.about.privacy.keys": (
            "Tu clave de API, y tus credenciales ORCID si las añades, se envían con cada "
            "solicitud a nuestro servidor, que las usa para hacer las llamadas. El servidor no "
            "las guarda ni las registra."
        ),
        "service.about.privacy.tab": (
            "En tu navegador permanecen solo en esta pestaña: la página no guarda nada en el "
            "navegador."
        ),
        "service.about.privacy.provider": (
            "La descripción del recurso y el texto de su página web se envían al proveedor de "
            "LLM que elijas."
        ),
        "service.about.privacy.registries": (
            "Los nombres de organizaciones y personas pueden consultarse en registros públicos "
            "como ROR, ISNI y ORCID."
        ),
        "service.about.batch.title": (
            "Usuarios avanzados: procesar muchos recursos a la vez desde la línea de comandos"
        ),
        "service.about.batch.intro": (
            "Esta página procesa un recurso a la vez. Para lotes, usa la línea de comandos de "
            "código abierto. Necesitas git y uv."
        ),
        "service.about.batch.files": (
            "Pon en una carpeta un archivo .json por recurso. Cada archivo contiene un objeto "
            "JSON, no una lista, y no se leen las subcarpetas."
        ),
        "service.about.batch.key": (
            "Escribe tu clave en el archivo .env. La configuración incluida, "
            "config/agents.yaml, usa el proveedor OpenCode (OPENCODE_API_KEY); para usar otro, "
            "cambia el proveedor y el modelo de cada agente en ese archivo."
        ),
        "service.about.batch.result": (
            "Cada recurso obtiene su propio archivo CDIF en out, como out/air-quality.json, más"
            " un archivo por cada formato de --export. Si un recurso falla, los demás "
            "continúan."
        ),
        "service.about.issue.title": "¿Algo falla o falta?",
        "service.about.issue.note": (
            "Se abre GitHub en una pestaña nueva. Nunca pegues claves de API ni otros secretos "
            "en un issue."
        ),
        "service.report_issue": "Informar de un problema",
        "service.provider_label": "Proveedor",
        "service.provider_verified": "Proveedor comprobado con una ejecución real.",
        "service.provider_unverified": (
            "Proveedor sin comprobar: aún no se ha hecho una ejecución real con él, y puede fallar."
        ),
        "service.verified_mark": "comprobado",
        "service.model_label": "Modelo (elígelo de la lista o escribe su identificador)",
        "service.models.load": "Cargar modelos",
        "service.models.need_key": "Escribe tu clave de API para cargar los modelos.",
        "service.models.loading": "Cargando modelos",
        "service.models.loaded": "{count} modelos disponibles.",
        "service.models.none": "El proveedor no devolvió modelos. Escribe el identificador.",
        "service.models.auth": "El proveedor rechazó la clave.",
        "service.models.failed": "No se pudo obtener la lista. Escribe el identificador.",
        "service.models.filter": "Filtrar la lista",
        "service.models.pick": "Elige un modelo",
        "service.model_needed": "Elige o escribe un modelo en Configuración.",
        "service.key_label": "Clave de API",
        "service.orcid.id_label": "ORCID client ID (opcional)",
        "service.orcid.secret_label": "ORCID client secret (opcional)",
        "service.orcid.both": "Indica el ID y el secreto de ORCID, o ninguno.",
        "service.subject_label": (
            "Clasificar el tema (Subject) de Dataverse: hace una llamada más al modelo con tu clave"
        ),
        "service.progress.fetching": "Leyendo la página",
        "service.progress.wave": "Paso {wave} de {total}: {agents}",
        "service.progress.done": "{agent}: listo",
        "service.progress.failed": "{agent}: falló",
        "service.ignored_keys": "Estas claves no se usan y no se enviaron: {keys}",
        "service.not_object": "El JSON debe ser un objeto.",
        "service.not_text": "El valor de '{name}' debe ser texto.",
        "service.guardrail": "Revisa {field}: {guardrail} {action}",
        "service.retry_confirm": (
            "Una solicitud que perdió la conexión puede terminar igualmente y cobrarse a tu "
            "clave. ¿Reintentar?"
        ),
        "service.connection_lost": "Se perdió la conexión antes de recibir el resultado.",
        "service.https_needed": "Esta página necesita HTTPS (o localhost).",
        "service.server_status": "El servidor respondió {status}.",
        "service.source": "Código fuente",
        "service.fonts": "Tipografías: Inter y Space Grotesk, SIL OFL 1.1.",
        "service.error.page_unreadable": (
            "No se pudo leer la página. Añade un título o una descripción."
        ),
        "service.error.timeout": "La solicitud tardó demasiado.",
        "service.error.restarting": (
            "El servicio se está reiniciando. Vuelve a intentarlo en unos instantes."
        ),
        "service.error.too_large": "La solicitud es demasiado grande.",
    },
    "en": {
        # -- overrides --
        "settings.intro": (
            "Your API key and ORCID credentials pass through our server to make the calls. "
            "They are not stored, and they stay only in this browser tab."
        ),
        "agents.intro": (
            "Each step of the pipeline is handled by one agent. This shows how it runs with "
            "the model chosen in Settings; it cannot be edited."
        ),
        "agents.prompt_readonly": "Prompt (read-only)",
        # -- only on the page --
        "service.intro": "Generate metadata about resources using LLMs (with your own API key).",
        "service.tab.about": "About",
        "service.about.title": "What is GEMA?",
        "service.about.what": (
            "GEMA uses several LLM agents to write research metadata from a minimal description"
            " of a resource: a URL, a title, a description or a DOI."
        ),
        "service.about.formats": "Output formats, with more to come:",
        "service.about.model.title": "Model and API key",
        "service.about.model.what": (
            "GEMA is optimized for DeepSeek V4.1 Flash, which is cheap and fast. You can get a "
            "key for it from, among others:"
        ),
        "service.about.model.tried": "(tried with GEMA)",
        "service.about.model.deepseek": "(there the model is called deepseek-flash)",
        "service.about.steps.title": "How to use it",
        "service.about.steps.key": "In Settings, choose a provider and paste your API key.",
        "service.about.steps.model": "Press Load models and choose a model, or type its id.",
        "service.about.steps.input": (
            "In Run, fill the form, paste JSON or upload a .json file. Give at least a URL, a "
            "title or a description."
        ),
        "service.about.steps.run": "Press Run. It can take a minute or more.",
        "service.about.steps.download": "Choose an export format and press Download.",
        "service.about.review": (
            "A model can be wrong: a person should review the metadata before using it."
        ),
        "service.about.closing": (
            "Closing the tab does not stop a run that has already started, and it may still be "
            "charged to your key."
        ),
        "service.about.privacy.title": "Your keys and your data",
        "service.about.privacy.keys": (
            "Your API key, and your ORCID credentials if you add them, are sent with each "
            "request to our server, which uses them to make the calls. The server does not "
            "store or log them."
        ),
        "service.about.privacy.tab": (
            "In your browser they stay only in this tab: the page saves nothing in the browser."
        ),
        "service.about.privacy.provider": (
            "The resource description and the text of its web page are sent to the LLM provider"
            " you choose."
        ),
        "service.about.privacy.registries": (
            "Names of organisations and people may be looked up in public registries such as "
            "ROR, ISNI and ORCID."
        ),
        "service.about.batch.title": (
            "Advanced users: run many resources at once from the command line"
        ),
        "service.about.batch.intro": (
            "This page processes one resource at a time. For batches, use the open-source "
            "command line. You need git and uv."
        ),
        "service.about.batch.files": (
            "Put one .json file per resource in a folder. Each file holds one JSON object, not "
            "a list, and subfolders are not read."
        ),
        "service.about.batch.key": (
            "Write your key in the .env file. The included configuration, config/agents.yaml, "
            "uses the OpenCode provider (OPENCODE_API_KEY); to use another, change the provider"
            " and model of each agent there."
        ),
        "service.about.batch.result": (
            "Each resource gets its own CDIF file in out, such as out/air-quality.json, plus "
            "one file per --export format. A resource that fails does not stop the others."
        ),
        "service.about.issue.title": "Something wrong or missing?",
        "service.about.issue.note": (
            "It opens GitHub in a new tab. Never paste API keys or other secrets into an issue."
        ),
        "service.report_issue": "Report an issue",
        "service.provider_label": "Provider",
        "service.provider_verified": "Provider checked with a real run.",
        "service.provider_unverified": (
            "Unverified provider: no real run has been made with it yet, and it may fail."
        ),
        "service.verified_mark": "verified",
        "service.model_label": "Model (pick from the list or type its id)",
        "service.models.load": "Load models",
        "service.models.need_key": "Enter your API key to load the models.",
        "service.models.loading": "Loading models",
        "service.models.loaded": "{count} models available.",
        "service.models.none": "The provider returned no models. Type the model id.",
        "service.models.auth": "The provider refused the key.",
        "service.models.failed": "The list could not be fetched. Type the model id.",
        "service.models.filter": "Filter the list",
        "service.models.pick": "Choose a model",
        "service.model_needed": "Choose or type a model in Settings.",
        "service.key_label": "API key",
        "service.orcid.id_label": "ORCID client ID (optional)",
        "service.orcid.secret_label": "ORCID client secret (optional)",
        "service.orcid.both": "Give both the ORCID client ID and secret, or neither.",
        "service.subject_label": (
            "Classify the Dataverse Subject: makes one more model call on your key"
        ),
        "service.progress.fetching": "Reading the page",
        "service.progress.wave": "Step {wave} of {total}: {agents}",
        "service.progress.done": "{agent}: done",
        "service.progress.failed": "{agent}: failed",
        "service.ignored_keys": "These keys are not used and were not sent: {keys}",
        "service.not_object": "The JSON must be an object.",
        "service.not_text": "The value of '{name}' must be text.",
        "service.guardrail": "Check {field}: {guardrail} {action}",
        "service.retry_confirm": (
            "A request that lost its connection may still finish and charge your key. Retry?"
        ),
        "service.connection_lost": "The connection was lost before a result arrived.",
        "service.https_needed": "This page needs HTTPS (or localhost).",
        "service.server_status": "The server answered {status}.",
        "service.source": "Source code",
        "service.fonts": "Fonts: Inter and Space Grotesk, SIL OFL 1.1.",
        "service.error.page_unreadable": (
            "The page could not be read. Add a title or a description."
        ),
        "service.error.timeout": "The request took too long.",
        "service.error.restarting": "The service is restarting. Try again shortly.",
        "service.error.too_large": "The request is too large.",
    },
}


def strings() -> dict[str, dict[str, str]]:
    return {lang: {**TRANSLATIONS[lang], **SERVICE_STRINGS[lang]} for lang in LANGUAGES}


def translator(language: str) -> Translate:
    """A shared-strings lookup bound to *language*."""

    def t(key: str, /, **kwargs: Any) -> str:
        return translate(language, key, DEFAULT_LANGUAGE, **kwargs)

    return t
