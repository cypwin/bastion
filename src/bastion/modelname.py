"""One spelling per model, by the rules Ollama uses.

Ollama reads ``qwen3``, ``qwen3:latest``, ``library/qwen3`` and
``registry.ollama.ai/library/qwen3:latest`` as one model, and ``/api/ps``
reports it as ``qwen3:latest``. The broker keys its queue, its ledger, its
in-flight counts, its leases and the swap brake by model name, so two spellings
of one model looked like two models: a request for a model that was already
loaded went down the swap path, with its pause and its brake token.

A name is folded where it enters the broker. The body forwarded to Ollama keeps
the client's own spelling.
"""

from __future__ import annotations

_DEFAULT_HOST = "registry.ollama.ai"
_DEFAULT_NAMESPACE = "library"
_DEFAULT_TAG = "latest"

# Far above any name Ollama has. A name goes into the log, the audit file, the queue
# and /broker/recent, and the body limit alone would let megabytes of it through.
_MAX_NAME = 256


def name_fault(field: str, name: object) -> str | None:
    """Why the name a client sent in ``field`` is refused, or ``None``.

    An empty one, or null, counts as left out. Whether that is allowed is up to the
    caller.
    """
    if not isinstance(name, str | None):
        return f"{field} must be a string"
    if name and (len(name) > _MAX_NAME or not name.isprintable()):
        return f"{field} must be a name of at most {_MAX_NAME} printable characters"
    return None


def canonical_model_name(name: str) -> str:
    """The spelling ``/api/ps`` uses: default parts left out, the tag always there.

    A name Ollama would not accept (empty, too many parts) and one that pins a
    digest come back unchanged; what to do with those is Ollama's business.
    """
    rest = name.strip()
    if not rest or "@" in rest:
        return name
    scheme, separator, after = rest.partition("://")
    if separator:
        if scheme.lower() not in ("http", "https"):
            return name
        rest = after
    *prefix, last = rest.split("/")
    model, _, tag = last.partition(":")
    if not model or len(prefix) > 2 or not all(prefix):
        return name
    if len(prefix) == 2 and prefix[0].lower() == _DEFAULT_HOST:
        prefix = prefix[1:]
    if len(prefix) == 1 and prefix[0].lower() == _DEFAULT_NAMESPACE:
        prefix = []
    return "/".join([*prefix, f"{model}:{tag or _DEFAULT_TAG}"])


def model_key(name: str) -> str:
    """A key that is equal for two spellings of one model. Ollama ignores case."""
    return canonical_model_name(name).lower()
