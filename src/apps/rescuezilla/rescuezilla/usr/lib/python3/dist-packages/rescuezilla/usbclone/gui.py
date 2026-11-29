# Copyright (C) 2026 Rescuezilla fork contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Single window, in Polish, for copying one pendrive to many."""
import signal
import threading
import time

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk, Pango  # noqa: E402

from usbclone import engine, guard  # noqa: E402
from usbclone.session import CloneSession, SessionError, progress_fraction  # noqa: E402

STATE_NAMES = {
    engine.WAITING: "czeka",
    engine.WRITING: "zapis",
    engine.VERIFYING: "sprawdzanie",
    engine.OK: "OK, zweryfikowano",
    engine.FAILED: "BŁĄD – kopia nieważna",
    engine.CANCELLED: "przerwano – kopia nieważna",
}


def _label(text="", bold=False):
    label = Gtk.Label(xalign=0)
    label.set_line_wrap(True)
    label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
    label.set_max_width_chars(70)
    if bold:
        label.set_markup("<b>{}</b>".format(GLib.markup_escape_text(text)))
    else:
        label.set_text(text)
    return label


class CloneWindow(Gtk.Window):
    def __init__(self, list_disks=guard.list_disks, gpt_check=guard.has_gpt):
        super().__init__(title="Kopiowanie pendrive'ów 1:N")
        self.list_disks = list_disks
        self.gpt_check = gpt_check
        self.set_default_size(720, 560)
        self.set_border_width(16)
        self.session = None
        self.running = False
        self.quit_when_done = False
        self.disks = {}
        self.checks = {}
        self.bars = []

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.add(outer)

        self.warning = _label()
        outer.pack_start(self.warning, False, False, 0)

        outer.pack_start(_label("1. Źródło (tylko odczyt)", bold=True), False, False, 0)
        self.source_combo = Gtk.ComboBoxText()
        self.source_combo.connect("changed", self._on_source_changed)
        outer.pack_start(self.source_combo, False, False, 0)

        outer.pack_start(
            _label("2. Cele (cała zawartość zostanie SKASOWANA)", bold=True),
            False,
            False,
            0,
        )
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.target_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        scroll.add(self.target_box)
        outer.pack_start(scroll, True, True, 0)

        self.status = _label()
        outer.pack_start(self.status, False, False, 0)
        self.total_bar = Gtk.ProgressBar(show_text=True)
        outer.pack_start(self.total_bar, False, False, 0)

        buttons = Gtk.Box(spacing=8)
        outer.pack_start(buttons, False, False, 0)
        self.refresh_button = Gtk.Button(label="Odśwież listę")
        self.refresh_button.connect("clicked", lambda _b: self.refresh())
        buttons.pack_start(self.refresh_button, False, False, 0)
        self.start_button = Gtk.Button(label="Kopiuj…")
        self.start_button.get_style_context().add_class("destructive-action")
        self.start_button.connect("clicked", self._on_start)
        buttons.pack_end(self.start_button, False, False, 0)
        self.cancel_button = Gtk.Button(label="Przerwij")
        self.cancel_button.connect("clicked", self._on_cancel)
        buttons.pack_end(self.cancel_button, False, False, 0)

        self.connect("delete-event", self._on_close)
        self.refresh()

    # --- drive selection -------------------------------------------------------------

    def refresh(self):
        try:
            all_disks = self.list_disks()
        except Exception as e:
            self.status.set_text("Nie można odczytać listy dysków: {}".format(e))
            return
        self.disks = {d.path: d for d in guard.usb_candidates(all_disks)}
        if guard.live_medium_unknown(all_disks):
            self.warning.set_text(
                "UWAGA: nie rozpoznano pendrive'a startowego (np. system działa z pamięci "
                "RAM). Sprawdź każdy dysk przed kopiowaniem."
            )
        else:
            self.warning.set_text("Pendrive startowy i dyski wewnętrzne są ukryte.")
        self.source_combo.remove_all()
        for path, disk in self.disks.items():
            self.source_combo.append(path, disk.describe())
        self.total_bar.set_fraction(0)
        self.status.set_text(
            "Wybierz źródło i co najmniej jeden cel."
            if len(self.disks) >= 2
            else "Podłącz co najmniej dwa dyski USB i naciśnij „Odśwież listę”."
        )
        # The source is never preselected: the user has to choose it.
        self._on_source_changed()
        self.cancel_button.set_sensitive(False)

    def _on_source_changed(self, *_args):
        for child in self.target_box.get_children():
            self.target_box.remove(child)
        self.checks = {}
        self.bars = []
        source = self.disks.get(self.source_combo.get_active_id())
        if source is not None:
            try:
                is_gpt = self.gpt_check(source.path, source.sector_size)
            except OSError as e:
                self.status.set_text("Nie można odczytać źródła: {}".format(e))
                self._update_start()
                return
            for path, disk in self.disks.items():
                if path == source.path:
                    continue
                reason = guard.target_problem(source, disk, is_gpt)
                text = disk.describe()
                if reason:
                    text += "\n   niedostępny: " + reason
                check = Gtk.CheckButton()
                check.add(_label(text))
                check.set_sensitive(reason is None)
                check.connect("toggled", lambda _c: self._update_start())
                self.target_box.pack_start(check, False, False, 0)
                self.checks[path] = check
        self.target_box.show_all()
        self._update_start()

    def selected_targets(self):
        return [p for p, c in self.checks.items() if c.get_active()]

    def _update_start(self):
        count = len(self.selected_targets())
        self.start_button.set_label(
            "Skopiuj (liczba celów: {})…".format(count) if count else "Kopiuj…"
        )
        self.start_button.set_sensitive(count > 0 and not self.running)

    # --- copying ---------------------------------------------------------------------

    def _on_start(self, _button):
        try:
            session = CloneSession(
                self.source_combo.get_active_id(),
                self.selected_targets(),
                list_disks=self.list_disks,
                expected={p: d.identity for p, d in self.disks.items()},
            )
        except Exception as e:
            self._message("Nie można rozpocząć", str(e))
            return
        if self._confirm(session):
            self._start(session)

    def build_confirm_dialog(self, session):
        dialog = Gtk.Dialog(title="Potwierdź kasowanie", transient_for=self, modal=True)
        dialog.add_button("Anuluj", Gtk.ResponseType.CANCEL)
        ok = dialog.add_button("Skasuj i kopiuj", Gtk.ResponseType.OK)
        ok.set_sensitive(False)
        box = dialog.get_content_area()
        box.set_spacing(8)
        box.set_border_width(12)
        source = session.source
        box.add(_label("Źródło: " + source.describe() + source.mount_note()))
        box.add(_label("Te dyski zostaną bezpowrotnie skasowane:", bold=True))
        for disk in session.targets:
            box.add(_label("• " + disk.describe() + disk.mount_note()))
        box.add(_label("Wpisz {}, aby potwierdzić:".format(guard.CONFIRMATION_WORD)))
        entry = Gtk.Entry()
        entry.connect(
            "changed",
            lambda e: ok.set_sensitive(e.get_text().strip() == guard.CONFIRMATION_WORD),
        )
        box.add(entry)
        dialog.show_all()
        return dialog, entry, ok

    def _confirm(self, session):
        dialog, _entry, _ok = self.build_confirm_dialog(session)
        response = dialog.run()
        dialog.destroy()
        return response == Gtk.ResponseType.OK

    def _start(self, session):
        self.session = session
        self.running = True
        for widget in (self.source_combo, self.target_box, self.refresh_button):
            widget.set_sensitive(False)
        self._show_progress_rows(session)
        self.cancel_button.set_sensitive(True)
        self._update_start()
        self.status.set_text("Kopiowanie… Nie wyjmuj dysków i nie wyłączaj komputera.")
        self.started = time.time()
        outcome = {}

        def work():
            try:
                outcome["ok"] = session.run()
            except Exception as e:
                outcome["error"] = str(e)
            finally:
                GLib.idle_add(self._finished, outcome)

        threading.Thread(target=work, daemon=True).start()
        GLib.timeout_add(500, self._tick)

    def _show_progress_rows(self, session):
        for child in self.target_box.get_children():
            self.target_box.remove(child)
        self.bars = []
        for disk in session.targets:
            self.target_box.pack_start(_label(disk.describe()), False, False, 0)
            bar = Gtk.ProgressBar(show_text=True)
            self.target_box.pack_start(bar, False, False, 0)
            self.bars.append(bar)
        self.target_box.show_all()

    def update_progress(self):
        job = self.session.job
        for bar, target in zip(self.bars, job.targets):
            done = target.written + target.verified
            fraction = min(1.0, done / (2.0 * job.size)) if job.size else 0.0
            bar.set_fraction(fraction)
            text = "{} – {:.0f}%".format(STATE_NAMES[target.state], 100 * fraction)
            if target.error and target.state == engine.FAILED:
                text += " ({})".format(target.error)
            bar.set_text(text)
        total = progress_fraction(job)
        self.total_bar.set_fraction(total)
        text = "Razem {:.0f}%".format(100 * total)
        elapsed = time.time() - self.started
        if 0.01 < total < 1 and elapsed > 5:
            text += " – zostało około {:.0f} min".format(
                max(1, elapsed * (1 - total) / total / 60)
            )
        self.total_bar.set_text(text)

    def _tick(self):
        if not self.running:
            return False
        self.update_progress()
        return True

    def _on_cancel(self, _button):
        if self.running:
            self.session.job.cancel()
            self.cancel_button.set_sensitive(False)
            self.status.set_text("Przerywanie…")

    def _finished(self, outcome):
        self.running = False
        if self.quit_when_done:
            Gtk.main_quit()
            return False
        self.cancel_button.set_sensitive(False)
        for widget in (self.source_combo, self.target_box, self.refresh_button):
            widget.set_sensitive(True)
        self._update_start()
        # A new run requires refreshing and choosing the drives again.
        self.start_button.set_sensitive(False)
        if "error" in outcome:
            self.status.set_text("Nie wykonano kopii: " + outcome["error"])
            self._message("Błąd", outcome["error"])
            return False
        self.update_progress()
        ok = sum(t.state == engine.OK for t in self.session.job.targets)
        text = "Zakończono: {} z {} kopii poprawnych.".format(
            ok, len(self.session.job.targets)
        )
        if self.session.report_path:
            text += " Raport: " + self.session.report_path
        self.status.set_text(text)
        self.total_bar.set_text("Zakończono")
        self._message(
            "Gotowe" if outcome.get("ok") else "Nie wszystkie kopie się udały",
            self.session.summary(),
        )
        return False

    def _message(self, title, text):
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.INFO,
            buttons=Gtk.ButtonsType.OK,
            text=title,
        )
        dialog.format_secondary_text(text)
        dialog.run()
        dialog.destroy()

    def on_signal(self):
        """Asked to terminate: stop the copy cleanly first, so bad copies get wiped."""
        if self.running:
            self.quit_when_done = True
            self.session.job.cancel()
        else:
            Gtk.main_quit()
        return True

    def _on_close(self, *_args):
        if self.running:
            self._message("Trwa kopiowanie", "Najpierw naciśnij „Przerwij” i poczekaj.")
            return True
        Gtk.main_quit()
        return False


def run():
    window = CloneWindow()
    window.show_all()
    for number in (signal.SIGTERM, signal.SIGHUP):
        GLib.unix_signal_add(GLib.PRIORITY_HIGH, number, window.on_signal)
    Gtk.main()
    return 0
