"""AI helpers of PrionRead — replaces prionread/backend/services/openai.js.

Same prompts and same return shapes as the Node service, but instead of
calling OpenAI directly it goes through the project's LLM layer
(tools/prionvault/services/llm_pool.py) with the provider chain
anthropic → openai → gemini: the first configured provider that answers
wins.

Failures are raised as `AIError` carrying the same `code` the Node service
attached to its errors (student_api maps them to HTTP statuses):
NOT_CONFIGURED, INVALID_KEY, RATE_LIMITED, UPSTREAM_ERROR, EMPTY_RESPONSE.
"""
from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

PROVIDERS = ["anthropic", "openai", "gemini"]
MAX_TOKENS = 600          # ~200 words in Spanish with some margin
_MAX_ATTEMPTS = 2         # per provider; these calls are interactive
_TIMEOUT = 60.0


class AIError(Exception):
    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.message = message
        self.code = code


def _configured() -> list[str]:
    """Providers of the chain whose API key is set."""
    from tools.prionvault.services import llm_pool
    return [p for p in PROVIDERS if os.environ.get(llm_pool._ENV_KEYS[p], "").strip()]


def _require_providers() -> list[str]:
    providers = _configured()
    if not providers:
        raise AIError("AI provider is not configured (no ANTHROPIC_API_KEY, OPENAI_API_KEY "
                      "or GEMINI_API_KEY set)", "NOT_CONFIGURED")
    return providers


def _error_from(detail: str) -> AIError:
    """Map an llm_pool failure message to the Node service's error codes."""
    low = (detail or "").lower()
    if "429" in low or "rate limit" in low or "rate_limit" in low or "quota" in low \
            or "resource_exhausted" in low or "credit balance" in low:
        return AIError("AI provider rate limit or quota exceeded", "RATE_LIMITED")
    if "401" in low or "invalid api key" in low or "invalid x-api-key" in low \
            or "authentication" in low or "api key not valid" in low or "incorrect api key" in low:
        return AIError("Invalid AI provider API key", "INVALID_KEY")
    if "non-json" in low or "not an object" in low:
        return AIError("AI provider returned invalid JSON", "UPSTREAM_ERROR")
    if "empty response" in low:
        return AIError("AI provider returned an empty response", "EMPTY_RESPONSE")
    return AIError(f"AI request failed: {detail or 'unknown error'}", "UPSTREAM_ERROR")


def build_prompt_content(article: dict) -> str:
    """Prompt context from the article data: the abstract if present,
    otherwise title + authors + journal as a fallback."""
    parts = [f"Título: {article.get('title')}"]
    if article.get("authors"):
        parts.append(f"Autores: {article['authors']}")
    if article.get("year"):
        parts.append(f"Año: {article['year']}")
    if article.get("journal"):
        parts.append(f"Revista: {article['journal']}")
    if article.get("abstract"):
        parts.append(f"\nAbstract:\n{article['abstract']}")
    else:
        parts.append("\n(Abstract no disponible — basarse en título, autores y contexto de la revista)")
    return "\n".join(parts)


_SUMMARY_SYSTEM = """Eres un asistente especializado en literatura científica biomédica.
Tu tarea es generar resúmenes estructurados de artículos científicos para estudiantes de doctorado.
Responde SIEMPRE en español. Sé preciso, conciso y usa terminología científica adecuada."""

_SUMMARY_USER = """Resume el siguiente artículo científico en aproximadamente 200 palabras.
Estructura el resumen en cuatro secciones claramente diferenciadas:
1. **Objetivos**: ¿Qué pregunta o hipótesis aborda el estudio?
2. **Métodos**: ¿Qué técnicas o enfoques experimentales se utilizaron?
3. **Resultados**: ¿Cuáles son los hallazgos principales?
4. **Conclusiones**: ¿Qué implicaciones tienen estos resultados?

Datos del artículo:
"""

_EVAL_SYSTEM = """Eres un experto en evaluación de comprensión lectora de artículos científicos biomédicos.
Genera preguntas de opción múltiple en español para evaluar la comprensión de un artículo.
Responde ÚNICAMENTE con JSON válido y sin texto adicional."""

_EVAL_USER = """Genera exactamente 5 preguntas de opción múltiple sobre el siguiente artículo científico.
Cada pregunta debe evaluar la comprensión real del contenido (objetivos, métodos, resultados o conclusiones).

Responde ÚNICAMENTE con este JSON (sin markdown, sin texto extra):
{
  "questions": [
    {
      "question": "Texto de la pregunta",
      "options": ["Opción A", "Opción B", "Opción C", "Opción D"],
      "correct": 0
    }
  ]
}

donde "correct" es el índice (0-3) de la opción correcta.

Datos del artículo:
"""


def generate_summary(article: dict) -> str:
    """Structured Spanish summary of a scientific article.

    `article`: {title, authors, year, journal, abstract}. Returns the text."""
    providers = _require_providers()
    from tools.prionvault.services import llm_pool
    user = _SUMMARY_USER + build_prompt_content(article)
    errors: list[str] = []
    for p in providers:
        try:
            result = llm_pool.call_llm(provider=p, system=_SUMMARY_SYSTEM, user=user,
                                       max_tokens=MAX_TOKENS, temperature=0.4,
                                       timeout=_TIMEOUT, max_attempts=_MAX_ATTEMPTS)
        except Exception as exc:          # next provider of the chain
            logger.info("prionread ai: %s failed (%s) — trying next", p, exc)
            errors.append(str(exc))
            continue
        text = (getattr(result, "text", "") or "").strip()
        if text:
            return text
        errors.append(f"{p} returned an empty response")
    raise _error_from("; ".join(errors))


def generate_evaluation(article: dict) -> list:
    """Multiple-choice comprehension questions for an article.

    Returns a list of {question, options, correct}; the caller must strip
    `correct` before sending them to the client."""
    providers = _require_providers()
    from tools.prionvault.services import llm_pool
    try:
        parsed, _info = llm_pool.call_llm_json_with_fallback(
            providers=providers, system=_EVAL_SYSTEM,
            user=_EVAL_USER + build_prompt_content(article),
            max_tokens=1200, timeout=_TIMEOUT, max_attempts=_MAX_ATTEMPTS)
    except Exception as exc:
        raise _error_from(str(exc)) from exc
    questions = parsed.get("questions") if isinstance(parsed, dict) else None
    if not isinstance(questions, list) or not questions:
        raise AIError("AI provider returned no questions", "UPSTREAM_ERROR")
    return questions
