"""Where the app keeps its files. Inside Flatpak these resolve under ~/.var/app/<app-id>/."""

import os


def _xdg(var, fallback):
    v = os.environ.get(var)
    return v if v else os.path.expanduser(fallback)


def data_dir():
    """Private data root (database, imported models/motions/backgrounds, secrets fallback)."""
    root = os.environ.get("CHARACTERCHAT_DATA_DIR") or os.path.join(_xdg("XDG_DATA_HOME", "~/.local/share"), "characterchat")
    os.makedirs(root, mode=0o700, exist_ok=True)
    return root


def config_dir():
    root = os.environ.get("CHARACTERCHAT_CONFIG_DIR") or os.path.join(_xdg("XDG_CONFIG_HOME", "~/.config"), "characterchat")
    os.makedirs(root, mode=0o700, exist_ok=True)
    return root


def resource_path(*parts):
    """Bundled read-only files (licenses, icon): $CHARACTERCHAT_PKGDATADIR, the install prefix, or the source tree."""
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.environ.get("CHARACTERCHAT_PKGDATADIR"),
        "/app/share/characterchat",
        os.path.join(os.path.dirname(here), "data"),
    ]
    for base in candidates:
        if base:
            p = os.path.join(base, *parts)
            if os.path.exists(p):
                return p
    return os.path.join(os.path.dirname(here), "data", *parts)
