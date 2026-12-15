"""Compatibility imports for the sizing rehearsal."""
from action_tracker.lite.pilot import *

if __name__ == "__main__":
    config=load_settings(overlay_paths=[os.environ["ACTION_TRACKER_CONFIG_PROFILE"]])
    print(json.dumps(migrate(config,Path(sys.argv[1])),ensure_ascii=False,indent=2))
