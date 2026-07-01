import os
import queue
import threading
from datetime import datetime
from pathlib import Path
from tkinter import BOTH, END, LEFT, RIGHT, X, W, E, Tk, StringVar, BooleanVar, ttk
import tkinter as tk

from bubilet_checkout import BubiletCheckoutBot
from ticket_agent import BubiletClient, GeminiClient, TicketAgent, TicketStore, WatchStore


def load_api_key(base_dir: Path) -> str:
    env_key = os.getenv("GEMINI_API_KEY", "").strip()
    if env_key:
        return env_key

    local_file = base_dir / "gemini_api_key.txt"
    if local_file.exists():
        return local_file.read_text(encoding="utf-8").strip()

    return ""


def load_model_name() -> str:
    return os.getenv("GEMINI_MODEL", "gemini-1.5-flash").strip() or "gemini-1.5-flash"


class BiletApp:
    def __init__(self, root: Tk):
        self.root = root
        self.root.title("Bilet Agent")
        self.root.geometry("1260x800")
        self.root.minsize(1120, 700)

        self.base_dir = Path(__file__).resolve().parent
        self.store = TicketStore(self.base_dir / "tickets.json")
        self.watchstore = WatchStore(self.base_dir / "watchlist.json")
        self.checkout_bot = BubiletCheckoutBot(self.base_dir)

        api_key = load_api_key(self.base_dir)
        gemini = GeminiClient(api_key, model=load_model_name()) if api_key else None
        self.agent = TicketAgent(
            store=self.store,
            gemini=gemini,
            bubilet=BubiletClient(),
            watchstore=self.watchstore,
            checkout_bot=self.checkout_bot,
        )

        self.event_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self.stop_event = threading.Event()
        self.selected_watch: str | None = None

        self.query_var = StringVar()
        self.subject_var = StringVar()
        self.kind_var = StringVar(value="person")
        self.interval_var = StringVar(value="5")
        self.auto_prepare_var = BooleanVar(value=True)
        self.status_var = StringVar(value="Ready")

        self._build_style()
        self._build_layout()
        self._bind_events()
        self._start_workers()
        self._refresh_watchlist()
        self._drain_queue()

    def _build_style(self) -> None:
        style = ttk.Style()
        style.theme_use("clam")

        self.root.configure(bg="#0f172a")
        style.configure("App.TFrame", background="#0f172a")
        style.configure("Card.TFrame", background="#111827")
        style.configure("Header.TFrame", background="#0b1220")
        style.configure("Title.TLabel", background="#0b1220", foreground="#f8fafc", font=("Segoe UI", 22, "bold"))
        style.configure("Sub.TLabel", background="#0b1220", foreground="#94a3b8", font=("Segoe UI", 10))
        style.configure("CardTitle.TLabel", background="#111827", foreground="#f8fafc", font=("Segoe UI", 13, "bold"))
        style.configure("CardBody.TLabel", background="#111827", foreground="#cbd5e1", font=("Segoe UI", 10))
        style.configure("Accent.TButton", font=("Segoe UI", 10, "bold"), padding=(14, 8))
        style.map("Accent.TButton", background=[("active", "#f59e0b"), ("!active", "#f97316")], foreground=[("!active", "#0b1220")])
        style.configure("Ghost.TButton", font=("Segoe UI", 10), padding=(12, 7))
        style.configure("Treeview", background="#0f172a", fieldbackground="#0f172a", foreground="#e2e8f0", rowheight=28, borderwidth=0)
        style.configure("Treeview.Heading", font=("Segoe UI", 10, "bold"), background="#1e293b", foreground="#e2e8f0")
        style.map("Treeview", background=[("selected", "#334155")], foreground=[("selected", "#f8fafc")])
        style.configure("TEntry", padding=6)
        style.configure("TCombobox", padding=6)
        style.configure("TSpinbox", padding=6)
        style.configure("TCheckbutton", background="#111827", foreground="#cbd5e1")

    def _build_layout(self) -> None:
        header = ttk.Frame(self.root, style="Header.TFrame", padding=(24, 20))
        header.pack(fill=X)
        ttk.Label(header, text="Bilet Agent", style="Title.TLabel").pack(anchor=W)
        ttk.Label(
            header,
            text="Bubilet'te ara, takip kur, bulunca en ucuz kategoriye kadar hazirla.",
            style="Sub.TLabel",
        ).pack(anchor=W, pady=(4, 0))

        content = ttk.Frame(self.root, style="App.TFrame", padding=(20, 18))
        content.pack(fill=BOTH, expand=True)

        left = ttk.Frame(content, style="App.TFrame")
        left.pack(side=LEFT, fill=BOTH, expand=False)
        right = ttk.Frame(content, style="App.TFrame")
        right.pack(side=RIGHT, fill=BOTH, expand=True, padx=(18, 0))

        self._build_search_card(left)
        self._build_watch_card(left)
        self._build_log_card(right)

        footer = ttk.Frame(self.root, style="Header.TFrame", padding=(20, 10))
        footer.pack(fill=X, side="bottom")
        ttk.Label(footer, textvariable=self.status_var, style="Sub.TLabel").pack(anchor=W)

    def _card(self, parent, title: str, subtitle: str = "") -> ttk.Frame:
        frame = ttk.Frame(parent, style="Card.TFrame", padding=18)
        frame.pack(fill=X, pady=(0, 16))
        ttk.Label(frame, text=title, style="CardTitle.TLabel").pack(anchor=W)
        if subtitle:
            ttk.Label(frame, text=subtitle, style="CardBody.TLabel", wraplength=340).pack(anchor=W, pady=(4, 12))
        return frame

    def _build_search_card(self, parent) -> None:
        card = self._card(parent, "Manual Search", "Write a name and let Bubilet find the nearest event.")

        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill=X, pady=(4, 8))
        ttk.Entry(row, textvariable=self.query_var).pack(side=LEFT, fill=X, expand=True)
        ttk.Button(row, text="Search", style="Accent.TButton", command=self.on_search).pack(side=LEFT, padx=(10, 0))
        ttk.Button(row, text="Prepare Cart", style="Ghost.TButton", command=self.prepare_selected).pack(side=LEFT, padx=(8, 0))

        row2 = ttk.Frame(card, style="Card.TFrame")
        row2.pack(fill=X)
        ttk.Button(row2, text="Clear", style="Ghost.TButton", command=self.clear_result).pack(side=LEFT)
        ttk.Button(row2, text="Refresh", style="Ghost.TButton", command=self._refresh_watchlist).pack(side=LEFT, padx=(8, 0))

    def _build_watch_card(self, parent) -> None:
        card = self._card(parent, "Watch List", "Add a person or group and check every N minutes.")

        form = ttk.Frame(card, style="Card.TFrame")
        form.pack(fill=X, pady=(6, 10))

        ttk.Label(form, text="Name", style="CardBody.TLabel").grid(row=0, column=0, sticky=W, pady=(0, 4))
        ttk.Label(form, text="Type", style="CardBody.TLabel").grid(row=0, column=1, sticky=W, padx=(10, 0), pady=(0, 4))
        ttk.Label(form, text="Minutes", style="CardBody.TLabel").grid(row=0, column=2, sticky=W, padx=(10, 0), pady=(0, 4))

        ttk.Entry(form, textvariable=self.subject_var, width=28).grid(row=1, column=0, sticky="ew")
        kind = ttk.Combobox(form, textvariable=self.kind_var, values=("person", "group"), width=10, state="readonly")
        kind.grid(row=1, column=1, sticky="ew", padx=(10, 0))
        interval = ttk.Spinbox(form, from_=1, to=240, textvariable=self.interval_var, width=8)
        interval.grid(row=1, column=2, sticky="ew", padx=(10, 0))
        form.columnconfigure(0, weight=1)
        form.columnconfigure(1, weight=0)
        form.columnconfigure(2, weight=0)

        ttk.Checkbutton(
            card,
            text="Auto prepare cart when found",
            variable=self.auto_prepare_var,
        ).pack(anchor=W, pady=(2, 8))

        buttons = ttk.Frame(card, style="Card.TFrame")
        buttons.pack(fill=X, pady=(6, 10))
        ttk.Button(buttons, text="Add Watch", style="Accent.TButton", command=self.add_watch).pack(side=LEFT)
        ttk.Button(buttons, text="Remove", style="Ghost.TButton", command=self.remove_selected).pack(side=LEFT, padx=(8, 0))
        ttk.Button(buttons, text="Check Now", style="Ghost.TButton", command=self.check_selected_now).pack(side=LEFT, padx=(8, 0))

        columns = ("subject", "kind", "interval", "status", "next")
        self.tree = ttk.Treeview(card, columns=columns, show="headings", height=10, selectmode="browse")
        self.tree.heading("subject", text="Name")
        self.tree.heading("kind", text="Type")
        self.tree.heading("interval", text="Minutes")
        self.tree.heading("status", text="Status")
        self.tree.heading("next", text="Next Check")
        self.tree.column("subject", width=170, anchor=W)
        self.tree.column("kind", width=80, anchor=W)
        self.tree.column("interval", width=80, anchor=E)
        self.tree.column("status", width=110, anchor=W)
        self.tree.column("next", width=140, anchor=W)
        self.tree.pack(fill=BOTH, expand=True)

    def _build_log_card(self, parent) -> None:
        card = self._card(parent, "Results", "Search results and automatic watch updates appear here.")

        result_box = tk.Text(
            card,
            height=11,
            bg="#0b1220",
            fg="#e2e8f0",
            insertbackground="#f8fafc",
            relief="flat",
            borderwidth=0,
            wrap="word",
            font=("Segoe UI", 10),
        )
        result_box.pack(fill=BOTH, expand=True)
        result_box.configure(state="disabled")
        self.result_box = result_box

        ttk.Label(card, text="Log", style="CardBody.TLabel").pack(anchor=W, pady=(14, 6))

        log_box = tk.Text(
            card,
            height=8,
            bg="#111827",
            fg="#cbd5e1",
            insertbackground="#f8fafc",
            relief="flat",
            borderwidth=0,
            wrap="word",
            font=("Segoe UI", 9),
        )
        log_box.pack(fill=BOTH, expand=True)
        log_box.configure(state="disabled")
        self.log_box = log_box

    def _bind_events(self) -> None:
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.tree.bind("<<TreeviewSelect>>", self.on_tree_select)

    def _start_workers(self) -> None:
        self.monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self.monitor_thread.start()

    def _monitor_loop(self) -> None:
        while not self.stop_event.wait(20):
            try:
                updates = self.agent.poll_watchlist()
                for message in updates:
                    self.event_queue.put(("log", f"[watch] {message}"))
                if updates:
                    self.event_queue.put(("refresh", ""))
            except Exception as exc:
                self.event_queue.put(("log", f"[watch] control error: {exc}"))

    def _drain_queue(self) -> None:
        try:
            while True:
                kind, payload = self.event_queue.get_nowait()
                if kind == "result":
                    self._set_text(self.result_box, payload)
                elif kind == "log":
                    self._append_text(self.log_box, payload)
                elif kind == "refresh":
                    self._refresh_watchlist()
                elif kind == "status":
                    self.status_var.set(payload)
        except queue.Empty:
            pass
        self.root.after(150, self._drain_queue)

    def _set_text(self, widget: tk.Text, text: str) -> None:
        widget.configure(state="normal")
        widget.delete("1.0", END)
        widget.insert(END, text)
        widget.configure(state="disabled")

    def _append_text(self, widget: tk.Text, text: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        widget.configure(state="normal")
        widget.insert(END, f"[{stamp}] {text}\n")
        widget.see(END)
        widget.configure(state="disabled")

    def clear_result(self) -> None:
        self._set_text(self.result_box, "")

    def on_search(self) -> None:
        subject = self.query_var.get().strip()
        if not subject:
            self.status_var.set("Enter a name first.")
            return
        self.status_var.set(f"Searching: {subject}")
        threading.Thread(target=self._do_search, args=(subject,), daemon=True).start()

    def prepare_selected(self) -> None:
        subject = self.query_var.get().strip() or self.subject_var.get().strip()
        if not subject:
            self.status_var.set("Enter a name first.")
            return
        self.status_var.set(f"Preparing cart: {subject}")
        threading.Thread(target=self._do_prepare, args=(subject,), daemon=True).start()

    def _do_search(self, subject: str) -> None:
        try:
            result = self.agent.check_subject(subject, self.kind_var.get() or None)
            if result:
                message = self.agent._format_result(result)
                self.event_queue.put(("result", message))
                self.event_queue.put(("log", f"Search complete: {subject}"))
                self.event_queue.put(("refresh", ""))
                self.event_queue.put(("status", f"Search complete: {subject}"))
                return
            self.event_queue.put(("result", f"No result found for '{subject}'."))
            self.event_queue.put(("status", f"No result found: {subject}"))
        except Exception as exc:
            self.event_queue.put(("result", f"Error: {exc}"))
            self.event_queue.put(("status", "Search failed."))

    def _do_prepare(self, subject: str) -> None:
        try:
            resolved_subject, _kind, aliases = self.agent._resolve_lookup(subject)
            candidate_list = [item for item in [resolved_subject, *aliases] if item]
            _, message = self.checkout_bot.prepare_purchase(candidate_list or subject)
            self.event_queue.put(("result", message))
            self.event_queue.put(("log", f"Cart prepared: {subject}"))
            self.event_queue.put(("status", f"Cart prep complete: {subject}"))
        except Exception as exc:
            self.event_queue.put(("result", f"Cart prep error: {exc}"))
            self.event_queue.put(("status", "Cart prep failed."))

    def add_watch(self) -> None:
        subject = self.subject_var.get().strip()
        if not subject:
            self.status_var.set("Enter a watch name.")
            return
        try:
            interval = int(self.interval_var.get())
        except ValueError:
            self.status_var.set("Minutes must be a number.")
            return

        kind = self.kind_var.get() or "person"
        self.watchstore.upsert(
            subject,
            kind,
            interval_minutes=interval,
            auto_prepare=self.auto_prepare_var.get(),
        )
        mode = "auto" if self.auto_prepare_var.get() else "manual"
        self.status_var.set(f"Watch added: {subject} / {interval} min / {mode}")
        self._append_text(self.log_box, f"Watch added: {subject} ({kind}) / {interval} min / {mode}")
        self._refresh_watchlist()

    def remove_selected(self) -> None:
        subject = self.selected_watch
        if not subject:
            self.status_var.set("Select a row first.")
            return
        removed = self.watchstore.remove(subject)
        if removed:
            self.status_var.set(f"Removed: {subject}")
            self._append_text(self.log_box, f"Removed from watchlist: {subject}")
            self.selected_watch = None
            self._refresh_watchlist()
        else:
            self.status_var.set("Selected entry not found.")

    def check_selected_now(self) -> None:
        subject = self.selected_watch or self.subject_var.get().strip()
        if not subject:
            self.status_var.set("Select or enter a name.")
            return
        self.status_var.set(f"Checking: {subject}")
        threading.Thread(target=self._do_search, args=(subject,), daemon=True).start()

    def on_tree_select(self, _event) -> None:
        item_id = self.tree.selection()
        if not item_id:
            return
        values = self.tree.item(item_id[0], "values")
        if not values:
            return
        subject, kind, interval = values[0], values[1], values[2]
        self.selected_watch = subject
        self.subject_var.set(subject)
        self.kind_var.set(kind)
        self.interval_var.set(interval)

    def _refresh_watchlist(self) -> None:
        for item in self.tree.get_children():
            self.tree.delete(item)
        for record in self.watchstore.list_active():
            next_text = "-"
            if record.next_check_at:
                next_text = datetime.fromtimestamp(record.next_check_at).strftime("%H:%M:%S")
            status = record.last_status or "pending"
            self.tree.insert(
                "",
                END,
                values=(record.subject, record.kind, record.interval_minutes, status, next_text),
            )

    def on_close(self) -> None:
        self.stop_event.set()
        try:
            self.checkout_bot.close()
        except Exception:
            pass
        self.root.after(50, self.root.destroy)


def main() -> None:
    root = Tk()
    BiletApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
