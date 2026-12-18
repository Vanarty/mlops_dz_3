import os
from pathlib import Path
from threading import Lock

from hydra import compose, initialize_config_dir
from omegaconf import OmegaConf

from nimbus import ROOT

_COMPOSE_LOCK = Lock()


def load_config(path=None):
    target = ROOT / Path(path or os.environ.get("CONFIG_PATH", "config/baseline.yaml"))
    if target.suffix == ".yaml":
        with _COMPOSE_LOCK, initialize_config_dir(config_dir=str(target.parent), version_base="1.3"):
            config = compose(config_name=target.name)
    else:
        # Hydra composes .yaml files. Keep standalone configs with other extensions readable.
        config = OmegaConf.load(target)
    return OmegaConf.to_container(config, resolve=True, throw_on_missing=True)
