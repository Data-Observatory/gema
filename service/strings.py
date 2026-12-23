"""The page's strings: the shared table plus what only the web page needs.

Some shared texts describe the desktop app and are false here, so they are overridden.
"""

from __future__ import annotations

from typing import Any

from metadata_enricher.ui_shared.translations import LANGUAGES, TRANSLATIONS, Translate, translate

# Visor's own default.
DEFAULT_LANGUAGE = "es"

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
        "service.intro": "Genera metadatos CDIF de un recurso con tu propia clave de API.",
        "service.menu_label": "Proveedor y modelo",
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
        "service.intro": "Generate CDIF metadata for one resource with your own API key.",
        "service.menu_label": "Provider and model",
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
