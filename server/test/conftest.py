"""Test isolation that does not depend on the host machine."""
import mimetypes
import os
import tempfile

# notmuch >= 0.32 runs hooks from $XDG_CONFIG_HOME/notmuch/<profile>/hooks
# even when NOTMUCH_CONFIG points at the test database. A user's post-new
# hook would then retag the test mails and break tag assertions.
os.environ["XDG_CONFIG_HOME"] = tempfile.mkdtemp(prefix="kukulkan-test-xdg-")

# mimetypes reads /etc/mime.types on first use. Tests that count calls to a
# mocked builtins.open would see that read too, so initialise it up front.
mimetypes.init()
