#!/usr/bin/env python3

import argparse
import atexit
import signal
import re
import subprocess
import sys

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkX11", "3.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")

from gi.repository import Gdk, GdkX11, GLib, Gtk, Pango, PangoCairo


KNOWN_STUCK_MODIFIERS = (
    "ISO_Level3_Shift",
    "Alt_R",
    "Alt_L",
    "Shift_L",
    "Shift_R",
    "Control_L",
    "Control_R",
    "Super_L",
    "Super_R",
    "Meta_L",
)


def parse_window_id(value):
    try:
        return int(value, 0)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "window-id invalido: usa decimal o hexadecimal (ej: 0x4600007)"
        ) from exc


def run_command(command):
    try:
        return subprocess.run(
            command,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except FileNotFoundError:
        return None


def has_command(command):
    proc = run_command([command, "--version"])
    return proc is not None


def parse_crop(value):
    parts = [p.strip() for p in value.split(",")]
    if len(parts) != 4:
        raise argparse.ArgumentTypeError(
            "--crop invalido. Usa formato x,y,ancho,alto (ej: 100,50,800,600)"
        )

    try:
        x = int(parts[0], 10)
        y = int(parts[1], 10)
        width = int(parts[2], 10)
        height = int(parts[3], 10)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "--crop invalido. Todos los valores deben ser enteros."
        ) from exc

    if width <= 0 or height <= 0:
        raise argparse.ArgumentTypeError(
            "--crop invalido. ancho y alto deben ser mayores que 0."
        )

    return x, y, width, height


def pick_window_id_with_xwininfo():
    proc = run_command(["xwininfo", "-int"])
    if proc is None:
        raise RuntimeError("No se encontro xwininfo. Instala xorg-xwininfo.")
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "No se pudo seleccionar ventana")
    match = re.search(r"Window id:\s*(\d+)", proc.stdout)
    if not match:
        raise RuntimeError("No pude leer el id de ventana desde xwininfo")
    return int(match.group(1), 10)


def list_windows():
    proc = run_command(["wmctrl", "-lx"])
    if proc is None:
        raise RuntimeError("No se encontro wmctrl. Instala wmctrl.")
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "No pude listar ventanas")

    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        print("No hay ventanas visibles para listar.")
        return

    print("ID_HEX        CLASE                     TITULO")
    for line in lines:
        parts = line.split(None, 4)
        if len(parts) < 5:
            continue
        win_hex, _, _, wm_class, title = parts
        print(f"{win_hex:<12} {wm_class:<25} {title}")


class MirrorApp:
    def __init__(
        self,
        window_id,
        fps,
        title,
        always_on_top,
        no_decorations,
        interactive,
        crop,
        crop_gui,
    ):
        self.window_id = int(window_id)
        self.interval_ms = max(15, int(round(1000.0 / max(1.0, fps))))
        self.interactive = interactive
        self.crop = crop
        self.crop_gui = crop_gui
        self.current_pixbuf = None
        self.source_window = None
        self.last_draw_transform = None
        self.last_capture_rect = None
        self.crop_select_mode = False
        self.crop_drag_active = False
        self.crop_drag_start_source = None
        self.crop_drag_current_source = None
        self.crop_toggle_button = None
        self.crop_status_label = None
        self.forwarded_keydowns = set()
        self.forwarded_buttons = set()
        self.cleanup_done = False
        self.signal_handlers_installed = False

        if self.interactive and not has_command("xdotool"):
            raise RuntimeError(
                "Modo interactivo requiere xdotool. Instala xdotool e intenta de nuevo."
            )

        self.win = Gtk.Window()
        self.win.set_title(title or f"Mirror 0x{self.window_id:x}")
        self.win.connect("destroy", self.on_destroy)
        self.win.connect("focus-out-event", self.on_focus_out)
        self.win.connect("key-press-event", self.on_key_press)
        self.win.connect("key-release-event", self.on_key_release)
        self.win.set_keep_above(always_on_top)
        self.win.set_decorated(not no_decorations)
        self.win.set_can_focus(True)

        if self.crop_gui:
            self.setup_crop_headerbar()

        self.area = Gtk.DrawingArea()
        self.area.connect("draw", self.on_draw)
        self.area.set_can_focus(True)
        self.area.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.SCROLL_MASK
        )
        self.area.connect("button-press-event", self.on_button_press)
        self.area.connect("button-release-event", self.on_button_release)
        self.area.connect("motion-notify-event", self.on_pointer_motion)
        self.area.connect("scroll-event", self.on_scroll)
        self.win.add(self.area)

        self.attach_source_window()
        if self.interactive:
            self.install_cleanup_handlers()
        self.win.show_all()

        GLib.timeout_add(self.interval_ms, self.refresh_frame)

    def setup_crop_headerbar(self):
        header = Gtk.HeaderBar()
        header.set_show_close_button(True)
        header.props.title = self.win.get_title()
        self.win.set_titlebar(header)

        self.crop_toggle_button = Gtk.ToggleButton.new_with_label("Recortar")
        self.crop_toggle_button.set_tooltip_text(
            "Activa seleccion de recorte con el mouse"
        )
        self.crop_toggle_button.connect("toggled", self.on_crop_toggle)
        header.pack_start(self.crop_toggle_button)

        reset_button = Gtk.Button.new_with_label("Reset")
        reset_button.set_tooltip_text("Quita el recorte actual")
        reset_button.connect("clicked", self.on_crop_reset)
        header.pack_start(reset_button)

        self.crop_status_label = Gtk.Label()
        self.crop_status_label.set_xalign(1.0)
        header.pack_end(self.crop_status_label)
        self.update_crop_status_label()

    def on_crop_toggle(self, button):
        self.crop_select_mode = bool(button.get_active())
        if not self.crop_select_mode:
            self.crop_drag_active = False
            self.crop_drag_start_source = None
            self.crop_drag_current_source = None
            self.area.queue_draw()

    def on_crop_reset(self, _button):
        self.crop = None
        self.crop_drag_active = False
        self.crop_drag_start_source = None
        self.crop_drag_current_source = None
        if self.crop_toggle_button is not None and self.crop_toggle_button.get_active():
            self.crop_toggle_button.set_active(False)
        self.update_crop_status_label()
        self.area.queue_draw()

    def update_crop_status_label(self):
        if self.crop_status_label is None:
            return
        if self.crop is None:
            self.crop_status_label.set_text("Sin recorte")
            return
        x, y, w, h = self.crop
        self.crop_status_label.set_text(f"Recorte {x},{y} {w}x{h}")

    def attach_source_window(self):
        display = Gdk.Display.get_default()
        if display is None:
            raise RuntimeError("No hay display grafico disponible")

        source = GdkX11.X11Window.foreign_new_for_display(display, self.window_id)
        if source is None:
            raise RuntimeError(
                f"No pude abrir la ventana 0x{self.window_id:x}. "
                "Asegurate de que siga abierta."
            )

        self.source_window = source
        sw = max(320, source.get_width())
        sh = max(200, source.get_height())
        self.win.set_default_size(sw, sh)

    def install_cleanup_handlers(self):
        if self.signal_handlers_installed:
            return
        self.signal_handlers_installed = True
        atexit.register(self.release_forwarded_input)
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            previous_handler = signal.getsignal(signum)

            def handler(received, frame, previous=previous_handler):
                if self.cleanup_done:
                    return
                self.release_forwarded_input()
                if callable(previous):
                    previous(received, frame)
                    return
                raise SystemExit(128 + received)

            signal.signal(signum, handler)

    def on_destroy(self, *_args):
        self.release_forwarded_input()
        Gtk.main_quit()

    def on_focus_out(self, *_args):
        self.release_forwarded_input()
        return False

    def release_forwarded_input(self):
        if not self.interactive or self.cleanup_done:
            return
        self.cleanup_done = True
        try:
            keys_to_release = list(self.forwarded_keydowns)
            keys_to_release.extend(
                key for key in KNOWN_STUCK_MODIFIERS if key not in self.forwarded_keydowns
            )
            for key_name in keys_to_release:
                self.release_key(key_name)

            for button in list(self.forwarded_buttons):
                self.release_button(button)
        finally:
            self.forwarded_keydowns.clear()
            self.forwarded_buttons.clear()
            self.cleanup_done = False

    def release_key(self, key_name):
        run_command(["xdotool", "keyup", "--window", str(self.window_id), key_name])
        run_command(["xdotool", "keyup", key_name])

    def release_button(self, button):
        run_command(["xdotool", "mouseup", "--window", str(self.window_id), str(button)])
        run_command(["xdotool", "mouseup", str(button)])

    def refresh_frame(self):
        if self.source_window is None:
            return True

        sw = max(1, self.source_window.get_width())
        sh = max(1, self.source_window.get_height())

        capture_rect = self.get_capture_rect(sw, sh)
        if capture_rect is None:
            self.current_pixbuf = None
            self.last_capture_rect = None
            self.area.queue_draw()
            return True

        cap_x, cap_y, cap_w, cap_h = capture_rect
        pix = Gdk.pixbuf_get_from_window(
            self.source_window, cap_x, cap_y, cap_w, cap_h
        )
        if pix is not None:
            self.current_pixbuf = pix
            self.last_capture_rect = capture_rect
            self.area.queue_draw()
        return True

    def get_capture_rect(self, source_width, source_height):
        if self.crop is None:
            return 0, 0, source_width, source_height

        crop_x, crop_y, crop_w, crop_h = self.crop

        # Allow negative origins to anchor from bottom/right.
        if crop_x < 0:
            crop_x = source_width + crop_x
        if crop_y < 0:
            crop_y = source_height + crop_y

        if source_width <= 0 or source_height <= 0:
            return None

        crop_x = max(0, min(source_width - 1, crop_x))
        crop_y = max(0, min(source_height - 1, crop_y))
        crop_w = min(crop_w, source_width - crop_x)
        crop_h = min(crop_h, source_height - crop_y)

        if crop_w <= 0 or crop_h <= 0:
            return None

        return crop_x, crop_y, crop_w, crop_h

    def on_draw(self, widget, cr):
        alloc = widget.get_allocation()
        width = max(1, alloc.width)
        height = max(1, alloc.height)

        cr.set_source_rgb(0.0, 0.0, 0.0)
        cr.paint()

        if self.current_pixbuf is None:
            self.last_draw_transform = None
            message = "Esperando imagen..."
            if self.crop is not None:
                message = "Region fuera de rango..."
            self.draw_center_text(cr, width, height, message)
            return False

        src_w = self.current_pixbuf.get_width()
        src_h = self.current_pixbuf.get_height()

        scale = min(float(width) / src_w, float(height) / src_h)
        draw_w = src_w * scale
        draw_h = src_h * scale
        off_x = (width - draw_w) / 2.0
        off_y = (height - draw_h) / 2.0
        self.last_draw_transform = {
            "off_x": off_x,
            "off_y": off_y,
            "scale": scale,
            "src_w": src_w,
            "src_h": src_h,
        }

        cr.save()
        cr.translate(off_x, off_y)
        cr.scale(scale, scale)
        Gdk.cairo_set_source_pixbuf(cr, self.current_pixbuf, 0, 0)
        cr.paint()
        cr.restore()

        self.draw_crop_selection_overlay(cr)
        return False

    def source_to_view_coords(self, source_x, source_y):
        if not self.last_draw_transform:
            return None

        off_x = self.last_draw_transform["off_x"]
        off_y = self.last_draw_transform["off_y"]
        scale = self.last_draw_transform["scale"]

        capture_x = 0
        capture_y = 0
        if self.last_capture_rect is not None:
            capture_x, capture_y, _, _ = self.last_capture_rect

        local_x = source_x - capture_x
        local_y = source_y - capture_y
        view_x = off_x + (local_x * scale)
        view_y = off_y + (local_y * scale)
        return view_x, view_y

    def source_rect_from_points(self, point_a, point_b):
        if point_a is None or point_b is None:
            return None

        x1 = min(point_a[0], point_b[0])
        y1 = min(point_a[1], point_b[1])
        x2 = max(point_a[0], point_b[0])
        y2 = max(point_a[1], point_b[1])
        return x1, y1, (x2 - x1 + 1), (y2 - y1 + 1)

    def draw_crop_selection_overlay(self, cr):
        if not self.crop_gui:
            return
        if not self.crop_select_mode:
            return

        selection_rect = self.source_rect_from_points(
            self.crop_drag_start_source, self.crop_drag_current_source
        )
        if selection_rect is None:
            return

        src_x, src_y, src_w, src_h = selection_rect
        view_top_left = self.source_to_view_coords(src_x, src_y)
        view_bottom_right = self.source_to_view_coords(src_x + src_w, src_y + src_h)
        if view_top_left is None or view_bottom_right is None:
            return

        vx1, vy1 = view_top_left
        vx2, vy2 = view_bottom_right
        draw_x = min(vx1, vx2)
        draw_y = min(vy1, vy2)
        draw_w = abs(vx2 - vx1)
        draw_h = abs(vy2 - vy1)
        if draw_w <= 0 or draw_h <= 0:
            return

        cr.save()
        cr.set_source_rgba(1.0, 0.84, 0.0, 0.22)
        cr.rectangle(draw_x, draw_y, draw_w, draw_h)
        cr.fill_preserve()
        cr.set_source_rgba(1.0, 0.84, 0.0, 0.95)
        cr.set_line_width(2.0)
        cr.stroke()
        cr.restore()

    def draw_center_text(self, cr, width, height, text):
        layout = self.area.create_pango_layout(text)
        desc = Pango.FontDescription("Sans 12")
        layout.set_font_description(desc)
        tw, th = layout.get_pixel_size()
        cr.set_source_rgb(0.8, 0.8, 0.8)
        cr.move_to((width - tw) / 2.0, (height - th) / 2.0)
        PangoCairo.show_layout(cr, layout)

    def on_key_press(self, _win, event):
        key = Gdk.keyval_name(event.keyval)

        if self.crop_gui and self.crop_select_mode and key == "Escape":
            if self.crop_toggle_button is not None and self.crop_toggle_button.get_active():
                self.crop_toggle_button.set_active(False)
            return True

        if self.crop_gui and key in ("c", "C"):
            if self.crop_toggle_button is not None:
                self.crop_toggle_button.set_active(
                    not self.crop_toggle_button.get_active()
                )
                return True

        if self.crop_gui and key in ("r", "R"):
            self.on_crop_reset(None)
            return True

        if self.interactive:
            # Dedicated escape hatch for interactive mode.
            if self.should_quit_shortcut(event):
                Gtk.main_quit()
                return True

            if not key:
                return False
            self.forward_key("keydown", key)
            return True

        if key == "Escape":
            Gtk.main_quit()
            return True
        if key in ("q", "Q") and (event.state & Gdk.ModifierType.CONTROL_MASK):
            Gtk.main_quit()
            return True
        return False

    def on_key_release(self, _win, event):
        if not self.interactive:
            return False
        key_name = Gdk.keyval_name(event.keyval)
        if not key_name:
            return False
        self.forward_key("keyup", key_name)
        return True

    def should_quit_shortcut(self, event):
        key_name = Gdk.keyval_name(event.keyval)
        if key_name not in ("q", "Q"):
            return False
        required = Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK
        return (event.state & required) == required

    def forward_key(self, command, key_name):
        if command == "keydown":
            self.forwarded_keydowns.add(key_name)

        proc = run_command(
            [
                "xdotool",
                command,
                "--window",
                str(self.window_id),
                key_name,
            ]
        )
        if command == "keyup":
            self.forwarded_keydowns.discard(key_name)
        if proc is None or proc.returncode != 0:
            self.release_forwarded_input()
            return False
        return True

    def map_to_source_coords(self, x, y):
        if not self.last_draw_transform:
            return None

        off_x = self.last_draw_transform["off_x"]
        off_y = self.last_draw_transform["off_y"]
        scale = self.last_draw_transform["scale"]
        src_w = self.last_draw_transform["src_w"]
        src_h = self.last_draw_transform["src_h"]

        if scale <= 0:
            return None

        local_x = (float(x) - off_x) / scale
        local_y = (float(y) - off_y) / scale

        if local_x < 0 or local_y < 0 or local_x >= src_w or local_y >= src_h:
            return None

        mapped_x = int(max(0, min(src_w - 1, local_x)))
        mapped_y = int(max(0, min(src_h - 1, local_y)))

        if self.last_capture_rect is not None:
            capture_x, capture_y, _, _ = self.last_capture_rect
            mapped_x += capture_x
            mapped_y += capture_y

        return mapped_x, mapped_y

    def forward_mouse_position(self, event):
        mapped = self.map_to_source_coords(event.x, event.y)
        if mapped is None:
            return False
        x, y = mapped
        run_command(
            [
                "xdotool",
                "mousemove",
                "--window",
                str(self.window_id),
                str(x),
                str(y),
            ]
        )
        return True

    def on_button_press(self, _widget, event):
        if self.crop_gui and self.crop_select_mode and int(event.button) == 1:
            self.win.grab_focus()
            self.area.grab_focus()
            mapped = self.map_to_source_coords(event.x, event.y)
            if mapped is None:
                return True
            self.crop_drag_active = True
            self.crop_drag_start_source = mapped
            self.crop_drag_current_source = mapped
            self.area.queue_draw()
            return True

        if not self.interactive:
            return False
        self.win.grab_focus()
        self.area.grab_focus()
        if not self.forward_mouse_position(event):
            return True
        button = int(event.button)
        self.forwarded_buttons.add(button)
        proc = run_command(
            [
                "xdotool",
                "mousedown",
                "--window",
                str(self.window_id),
                str(button),
            ]
        )
        if proc is None or proc.returncode != 0:
            self.release_forwarded_input()
        return True

    def on_button_release(self, _widget, event):
        if self.crop_gui and self.crop_select_mode and self.crop_drag_active:
            mapped = self.map_to_source_coords(event.x, event.y)
            if mapped is not None:
                self.crop_drag_current_source = mapped

            new_crop = self.source_rect_from_points(
                self.crop_drag_start_source, self.crop_drag_current_source
            )

            self.crop_drag_active = False
            self.crop_drag_start_source = None
            self.crop_drag_current_source = None

            if new_crop is not None:
                self.crop = new_crop
                self.update_crop_status_label()

            if self.crop_toggle_button is not None and self.crop_toggle_button.get_active():
                self.crop_toggle_button.set_active(False)
            self.area.queue_draw()
            return True

        if not self.interactive:
            return False
        if not self.forward_mouse_position(event):
            return True
        button = int(event.button)
        proc = run_command(
            [
                "xdotool",
                "mouseup",
                "--window",
                str(self.window_id),
                str(button),
            ]
        )
        self.forwarded_buttons.discard(button)
        if proc is None or proc.returncode != 0:
            self.release_forwarded_input()
        return True

    def on_pointer_motion(self, _widget, event):
        if self.crop_gui and self.crop_select_mode and self.crop_drag_active:
            mapped = self.map_to_source_coords(event.x, event.y)
            if mapped is not None:
                self.crop_drag_current_source = mapped
                self.area.queue_draw()
            return True

        if not self.interactive:
            return False
        drag_masks = (
            Gdk.ModifierType.BUTTON1_MASK
            | Gdk.ModifierType.BUTTON2_MASK
            | Gdk.ModifierType.BUTTON3_MASK
            | Gdk.ModifierType.BUTTON4_MASK
            | Gdk.ModifierType.BUTTON5_MASK
        )
        if not (event.state & drag_masks):
            return False
        self.forward_mouse_position(event)
        return True

    def on_scroll(self, _widget, event):
        if not self.interactive:
            return False
        if not self.forward_mouse_position(event):
            return True

        button_map = {
            Gdk.ScrollDirection.UP: 4,
            Gdk.ScrollDirection.DOWN: 5,
            Gdk.ScrollDirection.LEFT: 6,
            Gdk.ScrollDirection.RIGHT: 7,
        }

        button = button_map.get(event.direction)
        if button is None and event.direction == Gdk.ScrollDirection.SMOOTH:
            if abs(event.delta_y) >= abs(event.delta_x):
                button = 4 if event.delta_y < 0 else 5
            else:
                button = 6 if event.delta_x < 0 else 7

        if button is None:
            return True

        run_command(
            [
                "xdotool",
                "click",
                "--window",
                str(self.window_id),
                str(button),
            ]
        )
        return True


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description=(
            "Muestra una ventana espejo (solo visual) de otra ventana X11, "
            "redimensionable y con escala mantenida."
        )
    )
    parser.add_argument(
        "--window-id",
        type=parse_window_id,
        help="ID de ventana origen (decimal o hex, ej: 0x4600007)",
    )
    parser.add_argument(
        "--pick",
        action="store_true",
        help="Selecciona la ventana origen con el mouse (xwininfo)",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="Lista ventanas visibles y sale",
    )
    parser.add_argument(
        "--fps",
        type=float,
        default=30.0,
        help="Frames por segundo del espejo (default: 30)",
    )
    parser.add_argument(
        "--title",
        default=None,
        help="Titulo de la ventana espejo",
    )
    parser.add_argument(
        "--always-on-top",
        action="store_true",
        help="Mantener la ventana espejo encima",
    )
    parser.add_argument(
        "--no-decorations",
        action="store_true",
        help="Abrir sin bordes ni barra de titulo",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help=(
            "Reenviar clicks/scroll/teclado a la ventana origen (experimental, "
            "requiere xdotool)"
        ),
    )
    parser.add_argument(
        "--crop",
        type=parse_crop,
        default=None,
        metavar="X,Y,W,H",
        help=(
            "Captura solo una region de la ventana origen. "
            "Formato: x,y,ancho,alto (pixeles)."
        ),
    )
    parser.add_argument(
        "--crop-gui",
        action="store_true",
        help=(
            "Activa controles GUI para recortar con mouse "
            "(boton Recortar/Reset, teclas C y R)."
        ),
    )
    return parser.parse_args(argv)


def ensure_x11():
    display = Gdk.Display.get_default()
    return isinstance(display, GdkX11.X11Display)


def main(argv=None):
    args = parse_args(argv or sys.argv[1:])

    if args.list:
        list_windows()
        return 0

    if not ensure_x11():
        print("winmirror solo soporta X11 por ahora.", file=sys.stderr)
        return 1

    window_id = args.window_id
    if args.pick or window_id is None:
        print("Haz clic en la ventana que quieres espejar...")
        window_id = pick_window_id_with_xwininfo()
        print(f"Ventana seleccionada: 0x{window_id:x}")

    app = MirrorApp(
        window_id=window_id,
        fps=args.fps,
        title=args.title,
        always_on_top=args.always_on_top,
        no_decorations=args.no_decorations,
        interactive=args.interactive,
        crop=args.crop,
        crop_gui=args.crop_gui,
    )
    Gtk.main()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
