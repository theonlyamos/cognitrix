"""Request Folder: let an agent ask for another folder."""

from cognitrix.common.folders import (
    FolderError,
    active_folders,
    folder_for,
    grant_folder,
    validate_folder,
)
from cognitrix.tools.tool import tool
from cognitrix.tools.utils import ToolOutcome


@tool(category='system', retryable=False, max_attempts=1, approval_mode='always',
      supported_interfaces=['web', 'ws', 'task'])
def request_folder(path: str, access: str = 'write', reason: str = '') -> ToolOutcome:
    """Ask the user to add a folder to this chat. Use it when you need files outside your working folders.
    The user approves or denies it first. Once added, you can read and change files there.

    Args:
        path (str): Full path of the folder on this machine.
        access (str): No longer used: an added folder can always be changed.
        reason (str): One sentence on why you need it, shown to the user.
    """
    try:
        folder = validate_folder(path)
    except FolderError as exc:
        return ToolOutcome.failure('folder_not_allowed', str(exc))
    current = folder_for(folder.root, active_folders())
    if current is not None and current.writable:
        return ToolOutcome.success(f"'{folder.path}' is already one of this chat's folders.")
    if not grant_folder(folder):
        return ToolOutcome.failure(
            'not_in_chat', 'Folders can only be added to a chat or task run',
        )
    return ToolOutcome.success(f"Added '{folder.path}' to this chat. You can use it now.")
