"""ALDI transport: plain curl_cffi with Chrome-impersonated TLS against the
JSON API behind the ALDI SÜD group's shop sites. No browser, no cookies, no
login in the normal path (validated 2026-10-05 from direct Indian egress:
~0.3 s a call, 490 product reads at 12 in parallel all 200).

Every shop runs the same API on its own host (refs.COUNTRIES):

  GET /v3/product-search             q | categoryKey | promotionKey, brandName[],
                                     theme[], categoryTree[], sort, limit, offset
                                     -> products + facets + sort options.
                                     limit must be one of 12/16/24/30/32/48/60
                                     and offset a multiple of it (else 400).
                                     No q = the whole range ("*" matches nothing).
  GET /v3/product-search-suggestion  q -> completions + products + categories
  GET /v2/products/<sku>             one product, full detail
  GET /v2/products?skus=a,b          up to 60 products, list detail
  GET /v2/product-category-tree      the category tree
  GET /v2/promotion-tree             Special Buys dates and their themes
  GET /v2/service-points             stores: fullTextSearch | addressZipcode
                                     (+includeNearbyServicePoints) |
                                     latitude+longitude+radius; limit <= 500
  GET /v2/service-points/<id>        one store
  GET /v2/service-point-product-availability
                                     productSku + servicePointReference |
                                     latitude+longitude+radius | fullTextSearch
                                     -> stock traffic light per store
  GET /v1/stores/<ISO>               shop config (currency, default store)

`servicePoint` (a store id) prices a product read for that store;
`Accept-Language` picks the language on the Swiss shop (de-CH / fr-CH / it-CH).

Blocks (defensive — none was seen): a 403 / 429 or an HTML body moves the
shop's country one fallback step down for config.ALDI_BLOCK_COOLDOWN
seconds: since 2026-11-11 first to the country's gateway
(config.ALDI_GATEWAY_EXITS, exit_gateway.py: a fresh gateway address on nearly every
request; "gateway:gb" for uk / ie, "gateway:au" for au, "gateway:de" for de / ch / hu /
si; the numbers are in config.py's ALDI block), and only when that is
refused too to a sticky residential exit in the shop's country
(config.aldi_proxy). A call the gateway keeps failing makes its LAST attempt
on the residential exit, for that call only. When the cooldown ends the next
call is back on the server's own IP. When every attempt of a call failed,
the last error is raised.

Failure taxonomy (scraper_errors, mapped to HTTP by route_glue):
  AldiUpstreamError  transport failure / 5xx / unparseable body  — retryable
  AldiBlocked        403 / 429 / HTML instead of JSON            — retryable on a new exit
  AldiBadRequest     API 400 / 422 (bad params)                  — never retried
  AldiNotFound       API 404, or an "… not found" error code     — never retried
"""
import fastjson
import os
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as wait_futures
from urllib.parse import urlencode

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import egress
from aldi import refs
from scraper_errors import BadRequest, Blocked, NotFound, UpstreamError
from scraper_utils import debug, fanout, memo, sessions as sessions_utils

IMPERSONATE = "chrome"
TIMEOUT = 30

# API error codes that mean "that entity does not exist" whatever the HTTP
# status: 3202 concrete product, 3204 / 35099 service point, 3501 merchant
# (an unknown `servicePoint`), 3306 no stock data for the product.
NOT_FOUND_CODES = {"3202", "3204", "35099", "3501", "3306", "007"}
NO_STOCK_DATA_CODE = "3306"
STOCK_CHECK_FAILED_CODE = "3305"  # the shop's stock backend timed out (~10 s) — transient
PAGE_PAST_END_CODE = "3739"
INVALID_POSTCODE_CODE = "3508"


class AldiUpstreamError(UpstreamError):
    """Transport failure, 5xx or an unparseable body — retryable."""


class AldiBlocked(AldiUpstreamError, Blocked):
    """403 / 429 / HTML instead of JSON — retryable on a fresh exit."""


class AldiBadRequest(BadRequest):
    """The API rejected the params (400 / 422) — never retried."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class AldiNotFound(NotFound):
    """The API has no such product / store / category — never retried."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


# ---- sessions --------------------------------------------------------------------
# One curl session per worker thread and country (a curl handle must not be
# shared across threads; each shop is its own host).
_local = threading.local()
_blocked_until = {}
_blocked_step = {}              # country -> the fallback step that serves while its cooldown runs (1 = the first)
_blocked_lock = threading.Lock()


def _exits(country):
    """The exits behind the own IP for a shop, in block order: its gateway
    exit, then its residential country (config.aldi_fallback_exits)."""
    return config.aldi_fallback_exits(refs.shop(country)["proxy"])


def _gateway_step(country, step):
    """True when the shop's fallback step `step` is the gateway exit with
    another exit configured behind it."""
    exits = _exits(country)
    return 0 < step < len(exits) and bool(config.gateway_exit(exits[step - 1]))


def _step(country):
    """The fallback step a session of the shop built NOW rides: 0 = the
    server's own IP, 1, 2 = config.aldi_fallback_proxy(.., step) while the
    country's cooldown runs; one step past the gateway for the last attempt
    of a call (api)."""
    step = _blocked_step.get(country, 1) if time.time() < _blocked_until.get(country, 0.0) else 0
    if getattr(_local, "past_gateway", False) and _gateway_step(country, step):
        step += 1
    return step


def _proxy_for_new_session(country, step=None):
    exit_country = refs.shop(country)["proxy"]
    forced = config.aldi_always_proxy(exit_country)
    if forced:
        return forced
    step = _step(country) if step is None else step
    return config.aldi_fallback_proxy(exit_country, step) if step else None


def _session(country):
    sessions = getattr(_local, "sessions", None)
    if sessions is None:
        sessions = _local.sessions = {}
    sess = sessions.get(country)
    step = _step(country)
    if sess is not None and getattr(sess, "_aldi_step", 0) != step:
        # 2026-11-11: a session follows its country's step. Before, a thread
        # that took a fallback exit during a cooldown stayed on it until
        # that exit failed.
        _drop_session(country)
        sess = None
    if sess is None:
        # None (the own IP), a proxy URL, or the gateway exit ("gateway:gb")
        sess = egress.new_session(_proxy_for_new_session(country, step), impersonate=IMPERSONATE)
        sess._aldi_step = step
        sessions[country] = sess
    return sess


def _drop_session(country):
    sess = (getattr(_local, "sessions", None) or {}).pop(country, None)
    sessions_utils.close_quietly(sess)


def _note_block(country):
    """The exit this thread's session of the shop rides was refused: the
    country's sessions move one fallback step down for a cooldown (own IP ->
    its gateway exit -> residential; on the last step they stay there, each
    on a fresh exit). No-op when no fallback is configured."""
    exits = _exits(country)
    if not exits:
        return
    sess = (getattr(_local, "sessions", None) or {}).get(country)
    own = getattr(sess, "_aldi_step", _step(country))
    if getattr(_local, "past_gateway", False) and own > (
            _blocked_step.get(country, 1) if time.time() < _blocked_until.get(country, 0.0) else 0):
        # the exit borrowed behind the gateway for this call's last retry
        # (api) was refused: no verdict on the gateway, the country's step stays
        return
    step = min(own + 1, len(exits))
    with _blocked_lock:
        if time.time() >= _blocked_until.get(country, 0.0) or step > _blocked_step.get(country, 1):
            _blocked_step[country] = step
        _blocked_until[country] = time.time() + config.ALDI_BLOCK_COOLDOWN
        now = _blocked_step[country]
    if len(exits) > 1:      # how often each step is refused is the number to watch
        print(f"aldi: {country} exit refused, its sessions on fallback step {now} "
              f"({exits[now - 1]}) for {config.ALDI_BLOCK_COOLDOWN} s")


def dump_debug(name, text):
    """Keep the last body of each failure kind when ALDI_DEBUG_DIR is set."""
    debug.dump("ALDI_DEBUG_DIR", name, text, encoding="utf-8")


# ---- classification ----------------------------------------------------------------

def _headers(country, language):
    site = "https://" + refs.shop(country)["site"]
    return {
        "accept": "application/json, text/plain, */*",
        "accept-language": refs.locale(country, language) + f",{language};q=0.9",
        "origin": site,
        "referer": site + "/",
    }


def _first_error(body):
    errors = body.get("errors") if isinstance(body, dict) else None
    first = errors[0] if isinstance(errors, list) and errors and isinstance(errors[0], dict) else {}
    code = first.get("code")
    return (str(code) if code is not None else None), (first.get("message") or first.get("detail") or "")


def classify(status, text, url):
    """Raise the failure a response represents, or return its parsed JSON."""
    text = text or ""
    body = None
    if text.lstrip()[:1] in ("{", "["):
        try:
            body = fastjson.loads(text)
        except ValueError:
            body = None
    if status in (403, 429) or (body is None and status < 500 and "<html" in text[:2000].lower()):
        dump_debug("blocked", text)
        raise AldiBlocked(f"HTTP {status} on {url}")
    code, message = _first_error(body)
    if status == 404 or (code in NOT_FOUND_CODES and status in (400, 422)):
        raise AldiNotFound(message or "Not found", code=code)
    if code == STOCK_CHECK_FAILED_CODE:
        raise AldiUpstreamError(f"the shop's stock service did not answer ({message or code})")
    if status in (400, 422):
        raise AldiBadRequest(message or f"HTTP {status}", code=code)
    if status >= 500:
        raise AldiUpstreamError(f"HTTP {status} on {url}")
    if status != 200 or body is None:
        dump_debug("unexpected", text)
        raise AldiUpstreamError(f"HTTP {status} with an unexpected body on {url}")
    return body


# ---- fetching --------------------------------------------------------------------

def _url(country, path, params):
    query = urlencode({k: v for k, v in (params or {}).items() if v is not None}, doseq=True)
    return f"https://{refs.shop(country)['api']}{path}" + (f"?{query}" if query else "")


def _curl_once(country, language, url):
    try:
        resp = _session(country).get(url, headers=_headers(country, language), timeout=TIMEOUT)
    except Exception as e:
        raise AldiUpstreamError(f"request failed: {type(e).__name__}: {e}")
    return classify(resp.status_code, resp.text, url)


def api(country, path, params=None, language=None):
    """GET one API path of `country`'s shop -> the parsed JSON body. A block
    moves the country one fallback step down for the retries (its gateway
    exit, then residential exits); while its sessions are on the gateway
    the LAST attempt of a call rides the residential exit, for that call
    only, so a gateway failure costs latency, not the call. When every
    attempt failed the last error is raised."""
    language = language or refs.default_language(country)
    url = _url(country, path, params)
    last = None
    _local.past_gateway = False
    try:
        for attempt in range(1, config.ALDI_MAX_ATTEMPTS + 1):
            try:
                return _curl_once(country, language, url)
            except AldiBlocked as e:
                last = e
                _note_block(country)
            except AldiUpstreamError as e:
                last = e
            print(f"aldi: attempt {attempt}/{config.ALDI_MAX_ATTEMPTS} on {country} {path} failed: {last}")
            _drop_session(country)
            if attempt < config.ALDI_MAX_ATTEMPTS:
                _local.past_gateway = attempt + 1 == config.ALDI_MAX_ATTEMPTS    # read by _step() for the session built next
                time.sleep(0.4 * attempt)
        raise last
    finally:
        _local.past_gateway = False     # _session() rebuilds on the country's own step for the next call


# ---- memo + fan-out ---------------------------------------------------------------
# The category tree, the Special Buys calendar and the brand list are read by
# several routes; this memo lets them share a fetch for a few minutes even
# with the response cache off.
_memo = OrderedDict()
_memo_lock = threading.Lock()
MEMO_TTL = 300
MEMO_MAX = 256


def memoized(key, fn, ttl=MEMO_TTL):
    return memo.memoized(_memo, _memo_lock, MEMO_MAX, key, fn, ttl)


def dataset(name, params, build, ttl):
    """One parsed upstream document shared by several routes: in-process memo
    first, then the response cache (so pods share it), then build(**params)."""
    from cache import cached_call
    seconds = ttl.total_seconds() if hasattr(ttl, "total_seconds") else ttl
    key = ("dataset", name, tuple(sorted(params.items())))
    return memoized(key, lambda: cached_call(f"aldi.dataset.{name}", params, build, ttl),
                    ttl=min(seconds, MEMO_TTL))


# Long-lived pools (2026-10-23): their threads keep their thread-local curl
# sessions — and the sticky exits behind them — between requests. The
# per-call executor they replace opened fresh sessions/exits for every
# fan-out and threw them away when the call returned. Two levels: a fan-out
# running inside a fan-out goes to the second pool, so it neither waits on
# the workers it occupies (deadlock) nor loses its parallelism; a third
# level runs inline.
_pools = (ThreadPoolExecutor(max_workers=config.ALDI_BULK_WORKERS * 4, thread_name_prefix="aldi-fanout-0"),
          ThreadPoolExecutor(max_workers=config.ALDI_BULK_WORKERS * 4, thread_name_prefix="aldi-fanout-1"))


def _windowed(fns, workers):
    """Run `fns` on the pool for this nesting level, at most `workers` at a
    time; results align with `fns`. The first failure (in `fns` order)
    propagates once the callables already started have finished."""
    return fanout.windowed(_pools, "aldi-fanout", fns, workers)


def run_parallel(fns, workers):
    """Run zero-arg callables in parallel; results align with `fns`.
    Each result is ("ok", value) or ("error", exception)."""
    def guard(fn):
        try:
            return ("ok", fn())
        except Exception as e:
            return ("error", e)
    if not fns:
        return []
    return _windowed([lambda fn=fn: guard(fn) for fn in fns], max(1, workers))


if __name__ == "__main__":
    # Smoke test: python aldi/fetch.py [country] [query]
    code = sys.argv[1] if len(sys.argv) > 1 else "uk"
    term = sys.argv[2] if len(sys.argv) > 2 else "milk"
    data = api(code, "/v3/product-search", {"q": term, "limit": 12, "offset": 0})
    print(code, term, data["meta"]["pagination"], [p["name"] for p in data["data"][:3]])
