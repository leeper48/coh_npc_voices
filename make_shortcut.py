"""
Makes a "Sidekick VO" shortcut in the Start menu (and on the desktop), with
Sidekick's icon.  Right-click it and choose Pin to taskbar; the running
window then joins that button instead of showing as Python.

    venv\\Scripts\\python.exe make_shortcut.py
"""
import os
import sys

import pythoncom
from win32com.client import Dispatch
from win32com.propsys import propsys, pscon

NAME = "Sidekick VO"
# must match APP_ID in cnv/sidekick.py
APP_ID = "SidekickVO.CityOfHeroesVoices"

here = os.path.dirname(os.path.abspath(__file__))
launcher = os.path.join(here, "Sidekick (no console).vbs")
icon = os.path.join(here, "sidekick.ico")
wscript = os.path.join(os.environ["SystemRoot"], "System32", "wscript.exe")

pythoncom.CoInitialize()
shell = Dispatch("WScript.Shell")
# asked of Windows: the desktop may be OneDrive's
places = [shell.SpecialFolders("Programs"), shell.SpecialFolders("Desktop")]
for place in places:
    if not os.path.isdir(place):
        continue
    path = os.path.join(place, NAME + ".lnk")
    link = shell.CreateShortcut(path)
    link.TargetPath = wscript
    link.Arguments = '"%s"' % launcher
    link.WorkingDirectory = here
    link.IconLocation = icon
    link.Description = "City of Heroes voices"
    link.Save()

    store = propsys.SHGetPropertyStoreFromParsingName(
        path, None, 2, propsys.IID_IPropertyStore  # GPS_READWRITE
    )
    store.SetValue(pscon.PKEY_AppUserModel_ID, propsys.PROPVARIANTType(APP_ID))
    store.Commit()
    print("Made", path)

sys.exit(0)
