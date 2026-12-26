"""Keep the configured queue count in Proxmox's NVMe-oF connect command."""

import os
from pathlib import Path
import re
import stat
import tempfile

MODULE = Path("/usr/share/perl5/PVE/NVMeOF.pm")
MARKER = b"# managed by proxmox-storage-dependencies"
CONNECT = re.compile(
    rb"^(?P<indent>[ \t]*)\[\n[ \t]+\$NVME,[ \t]*\n"
    rb"(?P<arg_indent>[ \t]+)'connect',[ \t]*\n"
    rb"(?P<args>.*?)^(?P=indent)\],",
    re.MULTILINE | re.DOTALL,
)
OPTION = re.compile(
    rb"^[ \t]*(?P<quote>['\"])--nr-io-queues=\d+(?P=quote),[ \t]*"
    rb"(?P<managed>" + re.escape(MARKER) + rb")?\n",
    re.MULTILINE,
)


def update_connect(source, queues):
    if not queues and MARKER not in source:
        return source

    matches = list(CONNECT.finditer(source))
    if len(matches) != 1:
        raise ValueError("expected one recognizable nvme connect command")

    connect = matches[0]
    args = connect["args"]
    options = list(OPTION.finditer(args))
    other_args = OPTION.sub(b"", args)
    if len(options) > 1 or b"--nr-io-queues" in other_args or re.search(rb"['\"]-i['\"]", other_args):
        raise ValueError("found an ambiguous NVMe I/O queue argument")

    if queues:
        argument = b"%s'--nr-io-queues=%d', %s\n" % (connect["arg_indent"], queues, MARKER)
        args = OPTION.sub(lambda _: argument, args) if options else argument + args
    elif options and options[0]["managed"]:
        args = other_args
    else:
        raise ValueError("managed NVMe I/O queue argument is outside the expected connect command")

    return source[:connect.start("args")] + args + source[connect.end("args"):]


def apply_queues(queues, path=MODULE):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if queues:
            raise FileNotFoundError(f"{path} is unavailable") from None
        return False

    with os.fdopen(descriptor, "rb") as module:
        original = os.fstat(module.fileno())
        if not stat.S_ISREG(original.st_mode):
            raise ValueError(f"{path} is not a regular file")
        source = module.read()

    updated = update_connect(source, queues)
    if updated == source:
        return False

    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(updated)
            output.flush()
            os.fchown(output.fileno(), original.st_uid, original.st_gid)
            os.fchmod(output.fileno(), stat.S_IMODE(original.st_mode))
            os.fsync(output.fileno())
            output.close()
            current = path.lstat()
            if (current.st_dev, current.st_ino, current.st_ctime_ns) != (
                original.st_dev, original.st_ino, original.st_ctime_ns,
            ):
                raise OSError(f"{path} changed while applying the NVMe I/O queue setting")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return True
