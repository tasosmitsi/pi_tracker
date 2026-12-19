"""
Writing the small files in state.directory that keep the app's state across
restarts: alarm.json, heater.json. One file per concern, each with its own writer.
"""
import os


def write_atomically(path, text):
    """Temporary file, fsync, rename: a power cut while saving leaves the old or the new file, never half of one."""
    directory = os.path.dirname(path) or '.'
    os.makedirs(directory, exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    # fsync the directory too, so the rename itself survives a power cut
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
