from .base import registry
import glob
import os
import logging

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)


# importing dynamically so we can just drop compatable engine configurations
# into this directory and they just plug themselves in.  Each plugin registers
# itself and provides its own configuration widgets. 

engine_path = os.path.join(os.path.dirname(__file__), '*.py')

log.info(f'Loading TTS Engines... [{engine_path}]')
tts_engines = glob.glob(
    engine_path
)

for potential in tts_engines:
    # log.debug(f'Checking {potential} for TTS Engines...')
    if os.path.isfile(potential):
        module_name = os.path.splitext(os.path.basename(potential))[0]
        if module_name in ['base', '__init__']:
            continue

        full_module_name = "cnv.engines." + module_name
        log.info(f'Loading {full_module_name}')
        try:
            __import__(full_module_name, locals(), globals())
        except Exception as err:
            # One engine that can't load (for instance a missing system
            # library) shouldn't stop Sidekick; go on without that engine.
            log.warning(f'Skipping {full_module_name}, it failed to load: {err!r}')

log.info(f'* {registry.count()} TTS Engines loaded')
