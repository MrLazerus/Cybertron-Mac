#!/bin/bash
# Writes the Cybertron desktop defaults into the CURRENT user's home:
# XFCE settings (Tron wallpaper, dark theme, one panel, no session prompts, no
# compositor, no screensaver/locker/power manager), desktop launchers and the
# autostart entries. Always runs as the program user (gridctl program-create uses
# runuser; desktop-session.sh calls it on every start), never as root.
#
# Idempotent: does nothing once the stamp file matches DEFAULTS_VERSION.
# Bump DEFAULTS_VERSION to roll changed defaults out to existing programs;
# `program-defaults.sh --force` rewrites unconditionally.
set -eu

DEFAULTS_VERSION=1
ASSETS="${CYBERTRON_ASSETS:-/opt/cybertron/vm/assets}"
SESSION_DIR="${CYBERTRON_SESSION_DIR:-/opt/cybertron/vm/session}"
THEME_DIR="${CYBERTRON_THEME_DIR:-/usr/share/themes}"
ICON_DIR="${CYBERTRON_ICON_DIR:-/usr/share/icons}"

if [ "$(id -u)" = "0" ] && [ "${CYBERTRON_ALLOW_ROOT:-}" != "1" ]; then
    echo "program-defaults: refusing to run as root" >&2
    exit 1
fi
: "${HOME:?HOME not set}"

config="${HOME}/.config"
stamp="${config}/cybertron-defaults-version"
if [ "${1:-}" != "--force" ] && [ -f "$stamp" ] && [ "$(cat "$stamp" 2>/dev/null)" = "$DEFAULTS_VERSION" ]; then
    exit 0
fi

umask 022
xfconf="${config}/xfce4/xfconf/xfce-perchannel-xml"
mkdir -p "$xfconf" "${config}/autostart" "${config}/gtk-3.0" "${config}/xfce4/terminal" \
    "${HOME}/Desktop" "${HOME}/Downloads" "${HOME}/Documents" \
    "${HOME}/.local/share/applications" "${HOME}/.local/share/xfce4/helpers" \
    "${HOME}/.cybertron/inbox" "${HOME}/.cybertron/chrome-profile"
[ -e "${HOME}/.cybertron/terminal.log" ] || : > "${HOME}/.cybertron/terminal.log"

# ---- pick what is installed ------------------------------------------------
gtk_theme="Adwaita-dark"
wm_theme="Default"
if [ -d "${THEME_DIR}/Greybird-dark" ]; then
    gtk_theme="Greybird-dark"
    [ -d "${THEME_DIR}/Greybird-dark/xfwm4" ] && wm_theme="Greybird-dark"
fi
icon_theme="Adwaita"
for candidate in elementary-xfce-dark elementary-xfce-darker elementary-xfce; do
    if [ -d "${ICON_DIR}/${candidate}" ]; then icon_theme="$candidate"; break; fi
done
wallpaper="${ASSETS}/wallpaper.png"
[ -r "$wallpaper" ] || wallpaper="${ASSETS}/wallpaper.svg"

browser_name="Browser"
browser_icon="web-browser"
if [ -r /etc/cybertron/browser ]; then
    case "$(head -n 1 /etc/cybertron/browser)" in
        *google-chrome*) browser_name="Google Chrome"; browser_icon="google-chrome" ;;
        *chromium*) browser_name="Chromium"; browser_icon="chromium" ;;
    esac
fi

# ---- xfconf channels ---------------------------------------------------------
backdrop_block() {
    # $1 = xfdesktop monitor property name
    cat <<XML
      <property name="$1" type="empty">
        <property name="workspace0" type="empty">
          <property name="color-style" type="int" value="0"/>
          <property name="image-style" type="int" value="5"/>
          <property name="last-image" type="string" value="${wallpaper}"/>
          <property name="rgba1" type="array">
            <value type="double" value="0.019608"/>
            <value type="double" value="0.027451"/>
            <value type="double" value="0.039216"/>
            <value type="double" value="1"/>
          </property>
        </property>
      </property>
XML
}

{
    cat <<XML
<?xml version="1.0" encoding="UTF-8"?>
<channel name="xfce4-desktop" version="1.0">
  <property name="backdrop" type="empty">
    <property name="screen0" type="empty">
XML
    # Xtigervnc's RandR output is "VNC-0"; the others cover older xfdesktop naming.
    backdrop_block "monitorVNC-0"
    backdrop_block "monitor0"
    backdrop_block "monitorscreen"
    cat <<XML
    </property>
  </property>
  <property name="desktop-icons" type="empty">
    <property name="style" type="int" value="2"/>
    <property name="icon-size" type="uint" value="48"/>
    <property name="file-icons" type="empty">
      <property name="show-home" type="bool" value="false"/>
      <property name="show-filesystem" type="bool" value="false"/>
      <property name="show-trash" type="bool" value="false"/>
      <property name="show-removable" type="bool" value="false"/>
    </property>
  </property>
  <property name="desktop-menu" type="empty">
    <property name="show" type="bool" value="true"/>
  </property>
</channel>
XML
} > "${xfconf}/xfce4-desktop.xml"

cat > "${xfconf}/xfwm4.xml" <<XML
<?xml version="1.0" encoding="UTF-8"?>
<channel name="xfwm4" version="1.0">
  <property name="general" type="empty">
    <property name="theme" type="string" value="${wm_theme}"/>
    <property name="use_compositing" type="bool" value="false"/>
    <property name="workspace_count" type="int" value="1"/>
    <property name="title_font" type="string" value="DejaVu Sans Bold 9"/>
    <property name="button_layout" type="string" value="O|HMC"/>
    <property name="snap_to_border" type="bool" value="true"/>
    <property name="wrap_windows" type="bool" value="false"/>
    <property name="wrap_workspaces" type="bool" value="false"/>
    <property name="box_move" type="bool" value="false"/>
    <property name="box_resize" type="bool" value="false"/>
    <property name="focus_new" type="bool" value="true"/>
    <property name="raise_on_focus" type="bool" value="true"/>
    <property name="prevent_focus_stealing" type="bool" value="false"/>
  </property>
</channel>
XML

cat > "${xfconf}/xsettings.xml" <<XML
<?xml version="1.0" encoding="UTF-8"?>
<channel name="xsettings" version="1.0">
  <property name="Net" type="empty">
    <property name="ThemeName" type="string" value="${gtk_theme}"/>
    <property name="IconThemeName" type="string" value="${icon_theme}"/>
    <property name="EnableEventSounds" type="bool" value="false"/>
    <property name="EnableInputFeedbackSounds" type="bool" value="false"/>
  </property>
  <property name="Gtk" type="empty">
    <property name="FontName" type="string" value="DejaVu Sans 10"/>
    <property name="MonospaceFontName" type="string" value="DejaVu Sans Mono 10"/>
    <property name="CursorThemeName" type="string" value="Adwaita"/>
    <property name="DecorationLayout" type="string" value="menu:minimize,maximize,close"/>
  </property>
  <property name="Xft" type="empty">
    <property name="Antialias" type="int" value="1"/>
    <property name="Hinting" type="int" value="1"/>
    <property name="HintStyle" type="string" value="hintslight"/>
    <property name="RGBA" type="string" value="none"/>
    <property name="DPI" type="int" value="96"/>
  </property>
</channel>
XML

# No "save session?" prompts, no saved sessions, no lock on suspend, no
# suspend/hibernate entries: the desktop must come back identical every time.
cat > "${xfconf}/xfce4-session.xml" <<XML
<?xml version="1.0" encoding="UTF-8"?>
<channel name="xfce4-session" version="1.0">
  <property name="general" type="empty">
    <property name="SaveOnExit" type="bool" value="false"/>
    <property name="AutoSave" type="bool" value="false"/>
    <property name="PromptOnLogout" type="bool" value="false"/>
    <property name="LockCommand" type="string" value=""/>
  </property>
  <property name="chooser" type="empty">
    <property name="AlwaysDisplay" type="bool" value="false"/>
  </property>
  <property name="compat" type="empty">
    <property name="LaunchGNOME" type="bool" value="false"/>
    <property name="LaunchKDE" type="bool" value="false"/>
  </property>
  <property name="shutdown" type="empty">
    <property name="LockScreen" type="bool" value="false"/>
    <property name="ShowSuspend" type="bool" value="false"/>
    <property name="ShowHibernate" type="bool" value="false"/>
    <property name="ShowHybridSleep" type="bool" value="false"/>
    <property name="ShowSwitchUser" type="bool" value="false"/>
  </property>
</channel>
XML

# One panel (top, full width): applications menu, window buttons, clock.
# A ready-made config also suppresses the panel's first-run dialog.
cat > "${xfconf}/xfce4-panel.xml" <<XML
<?xml version="1.0" encoding="UTF-8"?>
<channel name="xfce4-panel" version="1.0">
  <property name="configver" type="int" value="2"/>
  <property name="panels" type="array">
    <value type="int" value="1"/>
    <property name="dark-mode" type="bool" value="true"/>
    <property name="panel-1" type="empty">
      <property name="position" type="string" value="p=6;x=0;y=0"/>
      <property name="length" type="uint" value="100"/>
      <property name="position-locked" type="bool" value="true"/>
      <property name="size" type="uint" value="30"/>
      <property name="icon-size" type="uint" value="16"/>
      <property name="autohide-behavior" type="uint" value="0"/>
      <property name="plugin-ids" type="array">
        <value type="int" value="1"/>
        <value type="int" value="2"/>
        <value type="int" value="3"/>
        <value type="int" value="4"/>
      </property>
    </property>
  </property>
  <property name="plugins" type="empty">
    <property name="plugin-1" type="string" value="applicationsmenu">
      <property name="show-button-title" type="bool" value="true"/>
      <property name="button-title" type="string" value=" GRID "/>
      <property name="show-tooltips" type="bool" value="false"/>
    </property>
    <property name="plugin-2" type="string" value="tasklist">
      <property name="grouping" type="uint" value="0"/>
      <property name="show-labels" type="bool" value="true"/>
      <property name="show-handle" type="bool" value="false"/>
      <property name="flat-buttons" type="bool" value="true"/>
    </property>
    <property name="plugin-3" type="string" value="separator">
      <property name="expand" type="bool" value="true"/>
      <property name="style" type="uint" value="0"/>
    </property>
    <property name="plugin-4" type="string" value="clock">
      <property name="mode" type="uint" value="2"/>
      <property name="digital-layout" type="uint" value="3"/>
      <property name="digital-time-format" type="string" value="%H:%M"/>
      <property name="digital-time-font" type="string" value="DejaVu Sans Mono Bold 10"/>
      <property name="digital-format" type="string" value="%H:%M"/>
    </property>
  </property>
</channel>
XML

# Tron colours for every terminal (xfce4-terminal >= 1.1 reads xfconf; the
# terminalrc below covers older versions).
cat > "${xfconf}/xfce4-terminal.xml" <<XML
<?xml version="1.0" encoding="UTF-8"?>
<channel name="xfce4-terminal" version="1.0">
  <property name="font-use-system" type="bool" value="false"/>
  <property name="font-name" type="string" value="DejaVu Sans Mono 10"/>
  <property name="color-foreground" type="string" value="#cfefff"/>
  <property name="color-background" type="string" value="#05070a"/>
  <property name="color-cursor" type="string" value="#00e5ff"/>
  <property name="color-cursor-use-default" type="bool" value="false"/>
  <property name="color-bold-use-default" type="bool" value="true"/>
  <property name="color-palette" type="string" value="#05070a;#ff2a4d;#7be36a;#ff8a00;#3aa0ff;#c77dff;#00e5ff;#cfefff;#5b7a8c;#ff5c77;#a4f296;#ffb04d;#7cc0ff;#dba8ff;#7af2ff;#ffffff"/>
  <property name="misc-menubar-default" type="bool" value="false"/>
  <property name="misc-toolbar-default" type="bool" value="false"/>
  <property name="misc-confirm-close" type="bool" value="false"/>
  <property name="misc-cursor-blinks" type="bool" value="true"/>
  <property name="scrolling-unlimited" type="bool" value="true"/>
  <property name="scrolling-bar" type="string" value="TERMINAL_SCROLLBAR_NONE"/>
  <property name="title-mode" type="string" value="TERMINAL_TITLE_REPLACE"/>
</channel>
XML

cat > "${config}/xfce4/terminal/terminalrc" <<RC
[Configuration]
FontUseSystem=FALSE
FontName=DejaVu Sans Mono 10
ColorForeground=#cfefff
ColorBackground=#05070a
ColorCursor=#00e5ff
ColorCursorUseDefault=FALSE
ColorPalette=#05070a;#ff2a4d;#7be36a;#ff8a00;#3aa0ff;#c77dff;#00e5ff;#cfefff;#5b7a8c;#ff5c77;#a4f296;#ffb04d;#7cc0ff;#dba8ff;#7af2ff;#ffffff
MiscMenubarDefault=FALSE
MiscToolbarDefault=FALSE
MiscConfirmClose=FALSE
ScrollingUnlimited=TRUE
ScrollingBar=TERMINAL_SCROLLBAR_NONE
RC

# If a screensaver/locker/power manager is installed anyway (full desktop
# images), keep it switched off for this account.
cat > "${xfconf}/xfce4-screensaver.xml" <<XML
<?xml version="1.0" encoding="UTF-8"?>
<channel name="xfce4-screensaver" version="1.0">
  <property name="saver" type="empty">
    <property name="enabled" type="bool" value="false"/>
    <property name="idle-activation" type="empty">
      <property name="enabled" type="bool" value="false"/>
    </property>
  </property>
  <property name="lock" type="empty">
    <property name="enabled" type="bool" value="false"/>
    <property name="saver-activation" type="empty">
      <property name="enabled" type="bool" value="false"/>
    </property>
  </property>
</channel>
XML

cat > "${xfconf}/xfce4-power-manager.xml" <<XML
<?xml version="1.0" encoding="UTF-8"?>
<channel name="xfce4-power-manager" version="1.0">
  <property name="xfce4-power-manager" type="empty">
    <property name="dpms-enabled" type="bool" value="false"/>
    <property name="blank-on-ac" type="int" value="0"/>
    <property name="blank-on-battery" type="int" value="0"/>
    <property name="dpms-on-ac-sleep" type="uint" value="0"/>
    <property name="dpms-on-ac-off" type="uint" value="0"/>
    <property name="inactivity-on-ac" type="uint" value="14"/>
    <property name="lock-screen-suspend-hibernate" type="bool" value="false"/>
    <property name="presentation-mode" type="bool" value="true"/>
    <property name="show-tray-icon" type="bool" value="false"/>
  </property>
</channel>
XML

for blocked in xfce4-screensaver light-locker xscreensaver xfce4-power-manager \
    gnome-screensaver xfce4-notes-autostart print-applet update-notifier blueman \
    nm-applet org.gnome.SettingsDaemon.Power gnome-keyring-pkcs11 \
    gnome-keyring-secrets gnome-keyring-ssh; do
    cat > "${config}/autostart/${blocked}.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=${blocked} (disabled by Cybertron)
Exec=/bin/true
Hidden=true
DESKTOP
done

# ---- GTK ---------------------------------------------------------------------
cat > "${config}/gtk-3.0/settings.ini" <<INI
[Settings]
gtk-theme-name=${gtk_theme}
gtk-icon-theme-name=${icon_theme}
gtk-font-name=DejaVu Sans 10
gtk-application-prefer-dark-theme=1
gtk-enable-event-sounds=0
gtk-enable-input-feedback-sounds=0
INI

cat > "${HOME}/.gtkrc-2.0" <<RC
gtk-theme-name="${gtk_theme}"
gtk-icon-theme-name="${icon_theme}"
gtk-font-name="DejaVu Sans 10"
RC

# ---- autostart ---------------------------------------------------------------
cat > "${config}/autostart/cybertron-init.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=Cybertron session setup
Exec=${SESSION_DIR}/desktop-autostart.sh
NoDisplay=true
X-GNOME-Autostart-enabled=true
DESKTOP

cat > "${config}/autostart/cybertron-terminal.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=PROGRAM TERMINAL
Comment=Live transcript of the commands this program runs
Exec=${SESSION_DIR}/program-terminal.sh --window
Icon=utilities-terminal
X-GNOME-Autostart-enabled=true
DESKTOP

# ---- launchers ---------------------------------------------------------------
browser_entry() {
    cat <<DESKTOP
[Desktop Entry]
Version=1.0
Type=Application
Name=${browser_name}
GenericName=Web Browser
Comment=The browser this program drives
Exec=${SESSION_DIR}/browser.sh %U
Icon=${browser_icon}
Terminal=false
StartupNotify=true
Categories=Network;WebBrowser;
MimeType=text/html;x-scheme-handler/http;x-scheme-handler/https;
DESKTOP
}
browser_entry > "${HOME}/Desktop/cybertron-browser.desktop"
browser_entry > "${HOME}/.local/share/applications/cybertron-browser.desktop"

cat > "${HOME}/Desktop/cybertron-terminal.desktop" <<DESKTOP
[Desktop Entry]
Version=1.0
Type=Application
Name=Terminal
Comment=Open a shell as this program
Exec=xfce4-terminal
Icon=utilities-terminal
Terminal=false
StartupNotify=true
Categories=System;TerminalEmulator;
DESKTOP

cat > "${HOME}/Desktop/cybertron-program-terminal.desktop" <<DESKTOP
[Desktop Entry]
Version=1.0
Type=Application
Name=Program Terminal
Comment=Live transcript of the commands this program runs
Exec=${SESSION_DIR}/program-terminal.sh --window
Icon=utilities-system-monitor
Terminal=false
Categories=System;
DESKTOP
chmod 0755 "${HOME}"/Desktop/cybertron-*.desktop

# Links opened from other apps (xdg-open, exo-open) go to the same browser.
cat > "${config}/mimeapps.list" <<LIST
[Default Applications]
text/html=cybertron-browser.desktop
x-scheme-handler/http=cybertron-browser.desktop
x-scheme-handler/https=cybertron-browser.desktop
x-scheme-handler/about=cybertron-browser.desktop
x-scheme-handler/unknown=cybertron-browser.desktop
LIST

cat > "${HOME}/.local/share/xfce4/helpers/custom-WebBrowser.desktop" <<DESKTOP
[Desktop Entry]
NoDisplay=true
Version=1.0
Encoding=UTF-8
Type=X-XFCE-Helper
X-XFCE-Category=WebBrowser
X-XFCE-CommandsWithParameter=${SESSION_DIR}/browser.sh "%s"
X-XFCE-Commands=${SESSION_DIR}/browser.sh
Icon=${browser_icon}
Name=${browser_name}
DESKTOP

cat > "${config}/xfce4/helpers.rc" <<RC
WebBrowser=custom-WebBrowser
TerminalEmulator=xfce4-terminal
FileManager=thunar
RC

cat > "${config}/user-dirs.dirs" <<DIRS
XDG_DESKTOP_DIR="\$HOME/Desktop"
XDG_DOWNLOAD_DIR="\$HOME/Downloads"
XDG_DOCUMENTS_DIR="\$HOME/Documents"
DIRS

printf '%s\n' "$DEFAULTS_VERSION" > "$stamp"
exit 0
