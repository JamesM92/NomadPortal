"""
NomadNet node server.

Serves pages and files from a local directory over the Reticulum network,
making this instance a first-class NomadNet node that any NomadNet client
can browse.

Pages live in <pages_dir>/ and are served at request path /page/<filename>.
Files live in <files_dir>/ and are served at request path /file/<filename>.
Sub-directories are supported; they are served at their relative path.

The node identity is persisted to <identity_file> so the destination hash
stays constant across restarts.
"""

import logging
import os
import signal
import subprocess
import threading
import time
from typing import Optional

log = logging.getLogger(__name__)


def _env_number(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, "") or default)
    except ValueError:
        return default
    return value if 0 < value < float("inf") else default


# Executable pages run on request from strangers. Each run has a time limit,
# and only a few run at once, so slow pages cannot occupy every web thread.
# Web and mesh visitors have separate slots so one cannot lock out the other.
PAGE_SCRIPT_TIMEOUT_S = _env_number("SITE_PAGE_TIMEOUT", 30.0)
PAGE_SLOT_WAIT_S = 2.0
_PAGE_SLOTS = max(1, int(_env_number("SITE_PAGE_MAX_RUNNING", 4)))
_WEB_SLOTS = threading.BoundedSemaphore(_PAGE_SLOTS)
_MESH_SLOTS = threading.BoundedSemaphore(_PAGE_SLOTS)


class PageScriptError(Exception):
    """An executable page could not be run to completion. The message is
    safe to show to the visitor."""


def _run_page_script(file_path: str, env: dict, slots) -> bytes:
    if not slots.acquire(timeout=PAGE_SLOT_WAIT_S):
        raise PageScriptError("The site is busy. Try again in a moment.")
    try:
        # Its own session, so a timeout can stop the script and anything it
        # started as one process group.
        with subprocess.Popen(
            [file_path], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, start_new_session=True,
        ) as proc:
            try:
                out, _ = proc.communicate(timeout=PAGE_SCRIPT_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                log.warning("An executable page hit the %ss time limit and was stopped",
                            PAGE_SCRIPT_TIMEOUT_S)
                raise PageScriptError("The page took too long to load.") from None
            return out
    finally:
        slots.release()

DEFAULT_ANNOUNCE_INTERVAL = 6 * 60 * 60  # 6 hours — matches NomadNet's own default
MIN_ANNOUNCE_INTERVAL     = 60           # 1 minute — guard against accidental flooding
MAX_ANNOUNCE_INTERVAL     = 24 * 60 * 60 # 24 hours — beyond this, peers' paths age out
RESCAN_INTERVAL    = 5  * 60   # re-scan pages/files every 5 minutes
START_ANNOUNCE_DELAY = 6        # seconds after start before first announce

_DEFAULT_INDEX = """>Welcome

This node is serving pages, but no `*index.mu`* was found in the pages directory.

If you are the node operator, create a file named `*index.mu`* in the pages directory to customise this page.
"""


class SiteServer:
    """Hosts a NomadNet node, serving pages and files over Reticulum."""

    def __init__(
        self,
        pages_dir: str,
        files_dir: str,
        identity_file: str,
        node_name: Optional[str] = None,
        auto_announce: bool = False,
        announce_interval: int = DEFAULT_ANNOUNCE_INTERVAL,
    ):
        # ``node_name=None`` means "auto-generate from the destination hash"
        # in start() — produces e.g. "NomadPortal-4d" so multiple NomadPortal
        # browsers on the same network can be told apart at a glance.
        #
        # ``auto_announce`` defaults False so a vanilla NomadPortal install
        # is a *silent* host: it still serves pages to anyone who knows the
        # hash, but it won't spam the network with broadcast announces.
        # Operators who actually want to publish their site flip this on.
        # Manual announces (Admin → Dashboard → "Announce now") always work.
        #
        # ``announce_interval`` controls how often the background loop
        # re-announces when ``auto_announce`` is on. The value is in seconds
        # and is clamped to ``[MIN_ANNOUNCE_INTERVAL, MAX_ANNOUNCE_INTERVAL]``.
        # The background loop reads ``self._announce_interval`` per
        # iteration, so admin-UI live updates take effect on the next tick.
        self._pages_dir         = pages_dir
        self._files_dir         = files_dir
        self._identity_file     = identity_file
        self._node_name         = node_name
        self._auto_announce     = auto_announce
        self._announce_interval = max(MIN_ANNOUNCE_INTERVAL,
                                      min(MAX_ANNOUNCE_INTERVAL,
                                          int(announce_interval)))
        self._dest          = None
        self._identity      = None
        self._node_hash: Optional[str] = None
        self._last_announce = 0.0
        self._last_rescan   = 0.0
        self._running       = False

    def start(self) -> str:
        """Start the node server. Returns the destination hexhash."""
        import RNS

        os.makedirs(self._pages_dir, exist_ok=True)
        os.makedirs(self._files_dir, exist_ok=True)

        # Load or create the persistent node identity. The actual path is
        # ``self._identity_file`` (operator-controlled config); we don't
        # echo it here because CodeQL's
        # ``py/clear-text-logging-sensitive-data`` rule heuristically
        # flags any variable named ``..._identity_file`` as "sensitive
        # data" being logged. Operators who need the path can grep
        # ``identity_file`` out of the config or run ``ls`` on
        # ``$RNS_CONFIG_DIR``.
        if os.path.exists(self._identity_file):
            self._identity = RNS.Identity.from_file(self._identity_file)
            log.info("Loaded site identity from disk")
        else:
            self._identity = RNS.Identity()
            self._identity.to_file(self._identity_file)
            log.info("Created and persisted a new site identity")

        # Register the nomadnetwork.node destination
        self._dest = RNS.Destination(
            self._identity,
            RNS.Destination.IN,
            RNS.Destination.SINGLE,
            "nomadnetwork",
            "node",
        )
        # No explicit set_proof_strategy() call, deliberately — verified
        # directly against markqvist/NomadNet's own real Node.py, which
        # doesn't set one either, leaving RNS's own default
        # (Destination.PROVE_NONE). This used to set PROVE_ALL here, an
        # unexplained deviation from the reference this module otherwise
        # mirrors closely. Found and fixed in the NomadPortal-Android
        # sister project after a live, reproducible bug report — "other
        # clients see the announce but the link times out" — confirmed
        # fixed by the reporter reaching the hosted site successfully
        # from another client immediately after removing this line, on a
        # build with no other change. RNS's own Destination.py shows
        # proof_strategy is read only by outbound proof-of-delivery
        # replies to plain Packets, never consulted by
        # incoming_link_request()/Link.validate_request() — so the exact
        # mechanism connecting PROVE_ALL to a broken Link handshake isn't
        # fully understood, but the fix is real and independently
        # verified, not guessed.
        self._dest.set_link_established_callback(self._peer_connected)

        self._node_hash = self._dest.hexhash

        # Auto-generate a unique-by-default name when the operator hasn't set
        # one. Suffix is the last 2 hex chars of the destination hash — short
        # enough to fit naturally in the sidebar, distinct enough that 20
        # NomadPortals on the same network are individually addressable.
        if not self._node_name:
            self._node_name = f"NomadPortal-{self._node_hash[-2:]}"

        self._register_pages()
        self._register_files()
        self._register_media()

        # node_hash and node_name are public identifiers (broadcast in
        # every announce), so logging them is operationally safe. But
        # CodeQL's clear-text-logging-sensitive-data rule heuristically
        # tags ``self._node_hash`` as identity-related and persistently
        # flagged this line through both v0.9.21's variable-drop and
        # v0.9.22's .replace-barrier approaches. Operators can correlate
        # this NomadPortal with announces by checking
        # /config/reticulum/site_identity.id directly; the startup log
        # confirms readiness without echoing the hash.
        log.info("Site node ready")

        # Announce shortly after start and then on a timer
        self._running = True
        t = threading.Thread(target=self._background_jobs, daemon=True)
        t.start()

        return self._node_hash

    def node_hash(self) -> Optional[str]:
        return self._node_hash

    def node_name(self) -> str:
        return self._node_name

    def files_dir(self) -> str:
        return self._files_dir

    def pages_dir(self) -> str:
        return self._pages_dir

    def static_page_paths(self) -> list:
        return static_page_paths(self._pages_dir)

    def read_static_page(self, path: str):
        return read_static_page(self._pages_dir, path)

    def fetch_page(
        self,
        path: str,
        local_identity_hex: str = "",
        field_data: Optional[dict] = None,
    ) -> tuple:
        """Serve a page directly from the filesystem (bypasses RNS link).

        Returns (content_bytes, error_str) — exactly one will be None.
        path should be the page path, e.g. '/index.mu' or '/page/index.mu'.

        `local_identity_hex` (optional) is the logged-in NomadPortal user's
        RNS identity hex. When provided, executable pages see it as
        `remote_identity` so they can render the user's fingerprint even
        though no Reticulum link is in play.

        `field_data` (optional) is a dict of `field_*` / `var_*` values to
        expose as env vars to executable pages. Lets local form submissions
        round-trip without going over Reticulum.
        """
        # Normalise to bare filename (strip /page/ prefix if present)
        p = path.strip("/")
        if p.startswith("page/"):
            p = p[len("page/"):]
        if not p:
            p = "index.mu"

        file_path = os.path.realpath(os.path.join(self._pages_dir, p))
        pages_root = os.path.realpath(self._pages_dir)
        if not file_path.startswith(pages_root + os.sep) and file_path != pages_root:
            return None, "Invalid path"
        if not os.path.isfile(file_path):
            return None, f"Page not found: {p}"

        # Access list: checked before anything is run or read.
        if not is_request_allowed(file_path, identity_hash_from_hex(local_identity_hex)):
            return NOT_ALLOWED_PAGE.encode("utf-8"), None

        try:
            if not _is_windows() and os.access(file_path, os.X_OK):
                # _build_env only forwards keys prefixed with `field_` /
                # `var_` to the executable's env. Over-RNS requests come
                # through browser.fetch_page which already prefixes; local
                # form submits arrive with bare keys (`action`, `username`,
                # …) so we apply the same prefix here for parity.
                norm_data = None
                if field_data:
                    norm_data = {}
                    for k, v in field_data.items():
                        if k.startswith("field_") or k.startswith("var_"):
                            norm_data[k] = v
                        else:
                            norm_data[f"field_{k}"] = v
                env = _build_env(
                    None,
                    local_identity_hex or None,
                    norm_data,
                    node_destination=self._node_hash,
                )
                return _run_page_script(file_path, env, _WEB_SLOTS), None
            with open(file_path, "rb") as fh:
                return fh.read(), None
        except PageScriptError as exc:
            return None, str(exc)
        except Exception as exc:
            log.error("Error serving local page %s: %s", file_path, exc)
            return None, str(exc)

    def announce(self) -> None:
        if self._dest is None:
            return
        try:
            self._dest.announce(app_data=self._node_name.encode("utf-8"))
            self._last_announce = time.time()
            log.info("Site node announced (%s)", self._node_hash[:16] if self._node_hash else "?")
        except Exception as exc:
            log.warning("Site announce failed: %s", exc)

    # ------------------------------------------------------------------
    # Page / file registration  (mirrors NomadNet's Node.register_pages)
    # ------------------------------------------------------------------

    def _register_pages(self) -> None:
        if self._dest is None:
            return

        pages: list[str] = []
        self._scan_dir(self._pages_dir, pages)

        # Register a default index if none exists
        has_index = any(p.endswith("/index.mu") or p.endswith(os.sep + "index.mu") for p in pages)
        root_index = os.path.join(self._pages_dir, "index.mu")
        if not has_index and not os.path.isfile(root_index):
            self._dest.register_request_handler(
                "/page/index.mu",
                response_generator=self._serve_default_index,
                allow=self._dest.ALLOW_ALL,
            )

        for full_path in pages:
            rel = full_path[len(self._pages_dir):]
            request_path = "/page" + rel.replace(os.sep, "/")
            try:
                self._dest.register_request_handler(
                    request_path,
                    response_generator=self._serve_page,
                    allow=self._dest.ALLOW_ALL,
                )
            except Exception:
                # CodeQL persistently flags any log line that includes a
                # filesystem-derived ``request_path`` as
                # clear-text-logging-sensitive-data. Both v0.9.21
                # (variable drop) and v0.9.22 (.replace barrier) failed
                # to clear it. Just log the exception server-side
                # without the path — operators can find the failing
                # page by inspecting the pages directory and reproducing
                # the registration call.
                log.debug("Page registration failed (see exception log)")
                log.exception("Page registration failure")

        self._last_rescan = time.time()
        log.debug("Registered %d page(s)", len(pages))

    def _register_media(self) -> None:
        """NomadNet's inline-image request. One handler for every image;
        which file may be read is decided per request (resolve_media_file)."""
        if self._dest is None:
            return
        self._dest.register_request_handler(
            "/media",
            response_generator=self._serve_media,
            allow=self._dest.ALLOW_ALL,
        )

    def _register_files(self) -> None:
        if self._dest is None:
            return

        files: list[str] = []
        self._scan_dir(self._files_dir, files)

        for full_path in files:
            rel = full_path[len(self._files_dir):]
            request_path = "/file" + rel.replace(os.sep, "/")
            try:
                self._dest.register_request_handler(
                    request_path,
                    response_generator=self._serve_file,
                    allow=self._dest.ALLOW_ALL,
                    auto_compress=32_000_000,
                )
            except Exception:
                # Same as the pages-register loop above — CodeQL flags
                # filesystem-derived path vars in log lines persistently.
                # Log the exception without echoing the path.
                log.debug("File registration failed (see exception log)")
                log.exception("File registration failure")

        log.debug("Registered %d file(s)", len(files))

    def _scan_dir(self, base: str, result: list) -> None:
        if not os.path.isdir(base):
            return
        for entry in os.listdir(base):
            if entry.startswith("."):
                continue
            full = os.path.join(base, entry)
            if os.path.isfile(full) and not entry.endswith(".allowed"):
                result.append(full)
            elif os.path.isdir(full):
                self._scan_dir(full, result)

    # ------------------------------------------------------------------
    # Request handlers
    # ------------------------------------------------------------------

    def _peer_connected(self, link) -> None:
        log.debug("Peer connected to site node")

    def _serve_page(self, path, data, request_id, link_id, remote_identity, requested_at):
        file_path = _inside(self._pages_dir, path.replace("/page", self._pages_dir, 1))
        if file_path is None:
            return b">Page Not Found\n\nThe requested page does not exist."
        log.debug("Page request served from the pages directory")
        try:
            if not os.path.isfile(file_path):
                return b">Page Not Found\n\nThe requested page does not exist."

            # Access list: checked before anything is run or read.
            if not is_request_allowed(file_path, getattr(remote_identity, "hash", None)):
                log.debug("Denying page request: requester not on the access list")
                return NOT_ALLOWED_PAGE.encode("utf-8")

            # Executable pages: run as a script and return stdout
            if not _is_windows() and os.access(file_path, os.X_OK):
                env = _build_env(link_id, remote_identity, data,
                                 node_destination=self._node_hash)
                try:
                    return _run_page_script(file_path, env, _MESH_SLOTS)
                except PageScriptError as exc:
                    return f">Page Unavailable\n\n{exc}".encode("utf-8")

            with open(file_path, "rb") as fh:
                return fh.read()

        except Exception as exc:
            log.error("Error serving page %s: %s", path, exc)
            return None

    def _serve_file(self, path, data, request_id, link_id, remote_identity, requested_at):
        file_path = _inside(self._files_dir, path.replace("/file", self._files_dir, 1))
        if file_path is None:
            return None
        file_name = path.replace("/file/", "", 1)
        try:
            if not is_request_allowed(file_path, getattr(remote_identity, "hash", None)):
                log.debug("Denying file request: requester not on the access list")
                return NOT_ALLOWED_PAGE.encode("utf-8")
            return [open(file_path, "rb"), {"name": file_name.encode("utf-8")}]
        except Exception as exc:
            log.error("Error serving file %s: %s", path, exc)
            return None

    def _serve_media(self, path, data, request_id, link_id, remote_identity, requested_at):
        """NomadNet's ``/media`` request: ``{"path": "/media/x.webp", ...}``.
        Answers with the image as a file response, ``False`` when it is
        absent, not WebP, or the requester is not allowed (as NomadNet
        does), and ``None`` for a malformed request."""
        if not isinstance(data, dict) or not isinstance(data.get("path"), str):
            return None
        file_path = resolve_media_file(
            self._pages_dir, data["path"], getattr(remote_identity, "hash", None),
            MESH_MEDIA_EXTS,
        )
        if file_path is None:
            return False
        try:
            return [open(file_path, "rb"), {"name": os.path.basename(file_path).encode("utf-8")}]
        except OSError:
            log.exception("Could not open media file")
            return False

    def _serve_default_index(self, path, data, request_id, link_id, remote_identity, requested_at):
        return _DEFAULT_INDEX.encode("utf-8")

    # ------------------------------------------------------------------
    # Background jobs
    # ------------------------------------------------------------------

    def _background_jobs(self) -> None:
        time.sleep(START_ANNOUNCE_DELAY)
        if self._auto_announce:
            self.announce()
        else:
            log.info(
                "Site node silent (auto-announce off) — hash %s reachable "
                "only by direct request. Flip Admin → Settings → "
                "Auto-announce to On (or set SITE_ANNOUNCE=true) to publish; "
                "the dashboard \"Announce now\" button is disabled while "
                "silent.",
                self._node_hash[:16] if self._node_hash else "?",
            )

        while self._running:
            time.sleep(60)
            # Wrap each iteration so a raise in announce() /
            # _register_pages() / _register_files() doesn't silently
            # kill the whole thread — that's the failure mode where
            # /healthz keeps reporting green (RNS is fine, interfaces
            # are up) but the site stops announcing without any
            # user-visible signal. Log and continue.
            try:
                now = time.time()
                if self._auto_announce and now - self._last_announce > self._announce_interval:
                    self.announce()
                if now - self._last_rescan > RESCAN_INTERVAL:
                    self._register_pages()
                    self._register_files()
            except Exception:
                log.exception(
                    "site_server background loop raised — continuing"
                )

    def last_announce_at(self) -> float:
        """Unix timestamp of the last successful announce, or 0 if we
        haven't announced yet. Used by /healthz to detect a silently-
        dead announce loop (green interfaces, running container, but
        no announces going out).
        """
        return self._last_announce

    def announce_interval(self) -> int:
        """The currently-configured announce interval (seconds).
        Live-updated by the admin route when it changes, so /healthz's
        "we should have announced by now" check sees the current value.
        """
        return self._announce_interval

    def auto_announce_enabled(self) -> bool:
        return self._auto_announce


def _is_windows() -> bool:
    import sys
    return sys.platform == "win32"


# ---------------------------------------------------------------------------
# Access lists  (<page>.allowed, NomadNet-compatible)
# ---------------------------------------------------------------------------

# What a refused requester is shown instead of the page.
NOT_ALLOWED_PAGE = (
    ">Request Not Allowed\n\n"
    "You are not authorised to carry out the request.\n"
)

_ALLOWED_HASH_HEX_LEN = 32          # a 128-bit identity hash, in hex
_ALLOWED_MAX_BYTES = 1024 * 1024
_ALLOWED_SCRIPT_TIMEOUT_S = 10.0


def load_allowed_hashes(allowed_path: str, timeout: float = _ALLOWED_SCRIPT_TIMEOUT_S):
    """Identity hashes listed in an ``.allowed`` file.

    Returns None when there is no such file (the page is unrestricted).
    Otherwise returns the set of listed hashes, which may be empty. The
    file holds one 32-hex-character identity hash per line; if it is
    executable it is run and its output is the list, as in NomadNet.

    Anything that goes wrong (unreadable file, failing or hanging script,
    no valid hashes) yields an empty set: a restricted page whose list
    cannot be read lets nobody in.
    """
    if not os.path.lexists(allowed_path):
        return None
    try:
        if not os.path.isfile(allowed_path):
            return set()
        if not _is_windows() and os.access(allowed_path, os.X_OK):
            result = subprocess.run(
                [allowed_path], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=timeout,
            )
            if result.returncode != 0:
                log.warning("Access list script exited non-zero; denying all")
                return set()
            raw = result.stdout
        else:
            with open(allowed_path, "rb") as fh:
                raw = fh.read(_ALLOWED_MAX_BYTES)
    except Exception:
        log.exception("Could not read an access list; denying all")
        return set()

    allowed = set()
    for line in raw.splitlines():
        text = line.strip().decode("utf-8", errors="ignore")
        if len(text) != _ALLOWED_HASH_HEX_LEN:
            continue
        try:
            allowed.add(bytes.fromhex(text))
        except ValueError:
            continue
    return allowed


def _inside(base: str, candidate: str):
    """``candidate`` tidied, or None if it is not inside ``base``. Lexical on
    purpose: ``..`` is refused, but a symlink the operator placed in the
    directory is still followed. Reticulum only calls a handler for a path
    it was registered under, so this is a second lock, not the only one."""
    base = os.path.normpath(base)
    full = os.path.normpath(candidate)
    if full == base or not full.startswith(base + os.sep):
        return None
    return full


def is_request_allowed(file_path: str, identity_hash) -> bool:
    """May this requester have the file at ``file_path``? ``identity_hash``
    is the requester's identity hash (bytes), or None if not identified."""
    allowed = load_allowed_hashes(file_path + ".allowed")
    if allowed is None:
        return True
    return identity_hash is not None and identity_hash in allowed


MEDIA_PREFIX = "/media/"
_MEDIA_MAX_PATH = 512
# What the web interface will serve: formats every browser draws. Over
# Reticulum NomadNet clients only accept WebP, so that is all we send.
WEB_MEDIA_EXTS = (".webp", ".png", ".jpg", ".jpeg", ".gif")
MESH_MEDIA_EXTS = (".webp",)


def resolve_media_file(pages_dir: str, media_path, identity_hash, extensions):
    """The file a ``/media/..`` request may read, or None.

    As in NomadNet, an image lives in the pages directory: ``/media/a.webp``
    is ``pages/a.webp``. The request is refused unless the path is a plain
    relative path under ``/media/`` (no ``..``, no hidden segments), the
    extension is one of ``extensions``, the real file (symlinks resolved)
    is inside the pages directory, and the requester passes the file's
    ``.allowed`` list if it has one.
    """
    if (not isinstance(media_path, str) or not media_path.startswith(MEDIA_PREFIX)
            or len(media_path) > _MEDIA_MAX_PATH or "\x00" in media_path):
        return None
    rel = media_path[len(MEDIA_PREFIX):]
    parts = rel.split("/")
    if not rel or any(p in ("", ".", "..") or p.startswith(".") for p in parts):
        return None
    if os.path.splitext(rel)[1].lower() not in extensions:
        return None
    root = os.path.realpath(pages_dir)
    full = os.path.realpath(os.path.join(root, rel))
    if not full.startswith(root + os.sep) or not os.path.isfile(full):
        return None
    if not is_request_allowed(full, identity_hash):
        return None
    return full


def identity_hash_from_hex(hexstr):
    try:
        return bytes.fromhex(hexstr) if hexstr else None
    except ValueError:
        return None


def _is_static_file(full: str) -> bool:
    """A plain, non-executable page file. Executable pages are scripts;
    anything that merely wants to *read* a page (search-engine rendering,
    the sitemap) must never run them."""
    return os.path.isfile(full) and (_is_windows() or not os.access(full, os.X_OK))


def static_page_paths(pages_dir: str) -> list:
    """Request paths (``/page/x.mu``) of every static page under
    ``pages_dir``, sorted. Skips executable pages, ``.allowed`` access
    files, access-restricted pages (those with a ``.allowed`` sibling) and
    anything hidden."""
    out = []
    root = os.path.realpath(pages_dir)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for name in sorted(filenames):
            if name.startswith(".") or name.endswith(".allowed"):
                continue
            full = os.path.join(dirpath, name)
            if os.path.exists(full + ".allowed"):
                continue                      # access-restricted page
            if _is_static_file(full):
                rel = os.path.relpath(full, root).replace(os.sep, "/")
                out.append("/page/" + rel)
    return out


def read_static_page(pages_dir: str, path: str):
    """Bytes of a static page, or None if it is missing, executable,
    hidden, access-restricted (has a ``.allowed`` sibling) or outside
    ``pages_dir``."""
    p = path.strip("/")
    if p == "page":
        p = ""
    elif p.startswith("page/"):
        p = p[len("page/"):]
    if not p:
        p = "index.mu"
    root = os.path.realpath(pages_dir)
    full = os.path.realpath(os.path.join(root, p))
    if not full.startswith(root + os.sep):
        return None
    if any(part.startswith(".") for part in os.path.relpath(full, root).split(os.sep)):
        return None
    if full.endswith(".allowed") or os.path.exists(full + ".allowed"):
        return None
    if not _is_static_file(full):
        return None
    try:
        with open(full, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def _build_env(link_id, remote_identity, data, node_destination=None) -> dict:
    """Build the env passed to executable pages.

    `remote_identity` may be an RNS.Identity (for link-served requests)
    or a hex string (for local NomadPortal users where the identity comes
    from the logged-in account, not from link.identify()).
    """
    env: dict = {}
    if "PATH" in os.environ:
        env["PATH"] = os.environ["PATH"]
    # Propagate PYTHONPATH so executable .mu pages can import packages
    # from the persistent /site/lib/ directory (set by entrypoint.sh).
    if "PYTHONPATH" in os.environ:
        env["PYTHONPATH"] = os.environ["PYTHONPATH"]
    if node_destination:
        env["node_destination"] = node_destination
    if link_id is not None:
        import RNS
        env["link_id"] = RNS.hexrep(link_id, delimit=False)
    if remote_identity is not None:
        if isinstance(remote_identity, str):
            env["remote_identity"] = remote_identity
        else:
            import RNS
            env["remote_identity"] = RNS.hexrep(remote_identity.hash, delimit=False)
    if data and isinstance(data, dict):
        for k, v in data.items():
            if not isinstance(k, str):
                continue
            # NomadNet's convention: form submissions arrive with `field_X`
            # keys but executable pages read them as `var_X`. We expose both
            # forms so authors can use either prefix; the `var_` form is
            # the documented one.
            if k.startswith("field_"):
                env[k] = v
                env["var_" + k[len("field_"):]] = v
            elif k.startswith("var_"):
                env[k] = v
    return env
