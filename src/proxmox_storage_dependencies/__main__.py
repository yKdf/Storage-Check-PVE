"""Internal entry point used by the packaged systemd units."""

import argparse
import logging

from .config import local_node, read_settings
from .daemon import run_daemon, set_armed, sync_nvme_queues


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("boot-mode", "arm", "disarm", "daemon", "nvme-queues", "reset-nvme-queues"))
    arguments = parser.parse_args()
    logging.basicConfig(format="%(levelname)s %(message)s", level=logging.INFO)
    try:
        if arguments.command == "boot-mode":
            print("managed" if read_settings(local_node()).enabled else "native")
        elif arguments.command == "daemon":
            run_daemon()
        elif arguments.command in ("nvme-queues", "reset-nvme-queues"):
            sync_nvme_queues(local_node(), reset=arguments.command == "reset-nvme-queues")
        else:
            set_armed(arguments.command == "arm")
    except (KeyError, ValueError, TypeError, OSError, RuntimeError) as error:
        logging.error("%s", error)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
