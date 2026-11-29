import sys
import time
import os
from PyQt5.QtWidgets import (
    QApplication, QWidget, QLabel, QPushButton, QVBoxLayout, QHBoxLayout,
    QInputDialog, QFileDialog, QDialog, QListWidget, QComboBox, QMessageBox,
)
from PyQt5.QtCore import Qt, QTimer, QObject
from PyQt5.QtGui import QGuiApplication, QCursor
import pygame.midi

from qt_midi_game import MidiGame
from qt_tetris_game import TetrisGame
from midi_utils import list_midi_output_devices, pick_default_midi_out_id
from external_process import (
    STOPPED, ALREADY_EXITED,
    find_python_command, launch_script, launch_app, stop_external,
)
from xplatform_window import (
    make_click_through,
    raise_topmost_noactivate,
    activate_for_input,
    show_fullscreen_borderless,
)


# --- mac の .app を正規化するヘルパー ---
def normalize_to_app_bundle(path: str) -> str:
    p = path
    while p and not p.lower().endswith(".app"):
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    return p if p and p.lower().endswith(".app") else path

def focus_window_soft(widget):
    """Qtだけで“できるだけ”アクティブ＆フォーカスを渡す（Z順は変えない）"""
    if not widget: return
    try:
        # 最小化されていれば戻す
        if widget.windowState() & Qt.WindowMinimized:
            widget.setWindowState(widget.windowState() & ~Qt.WindowMinimized)
        widget.show()  # 可視を保証（raise_はしない）
        widget.setFocus(Qt.ActiveWindowFocusReason)
        widget.activateWindow()  # ← 通常はこれでOK（TopMostでなくても可）
    except Exception:
        pass
# どこか共通utilsに
def bring_front_noactivate(widget):
    widget.raise_()  # Qt側のZ順
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        SWP_NOMOVE=0x2; SWP_NOSIZE=0x1; SWP_NOACTIVATE=0x10; SWP_SHOWWINDOW=0x40
        HWND_TOPMOST = -1
        hwnd = int(widget.winId())
        user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW)
    except Exception:
        # 非Windowsでも安全に無視
        pass


def format_mmss(seconds: float) -> str:
        total = max(0, int(round(seconds)))  # 四捨五入して負は0に
        m, s = divmod(total, 60)
        return f"{m:02d}分{s:02d}秒"
    
def win_force_topmost(widget, on=True):
    try:
        import ctypes, sys
        if sys.platform != "win32":
            return
        hwnd = int(widget.winId())
        GWL_EXSTYLE = -20
        WS_EX_LAYERED = 0x00080000
        user32 = ctypes.windll.user32
        # 位置は変えずに「最前面/解除」だけ切替
        SWP_NOMOVE=0x2; SWP_NOSIZE=0x1; SWP_NOACTIVATE=0x10; SWP_SHOWWINDOW=0x40
        HWND_TOPMOST=-1; HWND_NOTOPMOST=-2
        user32.SetWindowPos(
            hwnd,
            HWND_TOPMOST if on else HWND_NOTOPMOST,
            0, 0, 0, 0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW
        )
    except Exception:
        pass

def force_to_screen(widget: QWidget, screen):
    """widget を強制的に screen 側に割り当て＆左上に移動"""
    widget.setAttribute(Qt.WA_NativeWindow, True)
    widget.winId()
    h = widget.windowHandle()
    if h and screen:
        h.setScreen(screen)
    g = screen.geometry()
    widget.move(g.topLeft())
class PreviewController(QObject):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._owner = parent
        self._timer = None
        self._widget = None
        self._step = 0.0
        self._target = 1.0
        # ここから追加：他画面ホワイトアウト
        # ↓ 白オーバーレイ用（これがないと AttributeError）
        self._whiteouts = []
        self._white_timer = None
        self._white_keepalive = None  # ← 最前面維持タイマー
        self._front_keepalive = None   # ← 追加：ゲーム窓の押し上げタイマー


    # PreviewController.start を置き換え
    def start(self, widget, *, start_opacity=0.1, end_opacity=0.7,
            duration_ms=30000, interval_ms=200, fullscreen=None, screen=None,
            input_through=True):
        self.stop()
        self._widget = widget
        was_full = widget.isFullScreen()

        # 先にネイティブ化
        widget.setAttribute(Qt.WA_NativeWindow, True)
        widget.winId()

        # ← ここをゲーム側の共通関数に委譲
        if input_through:
            make_click_through(widget, True, keep_topmost=True)
        else:
            # 透過を使わない開始パス
            widget.setAttribute(Qt.WA_TransparentForMouseEvents, False)
            f = widget.windowFlags()
            f |= Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
            widget.setWindowFlags(f)
            widget.show()

        widget.setWindowOpacity(float(start_opacity))

        if fullscreen is None:
            fullscreen = was_full
        (widget.showFullScreen() if fullscreen else widget.show())

        # 表示後にスクリーンを確実に合わせる（ここでハンドル再生成される事がある）
        if screen is not None:
            try:
                force_to_screen(widget, screen)
            except Exception:
                pass

        # 表示後にもう一度“念押し”でクリック透過を適用
                # 表示後に“念押し”でクリック透過と最前面を再適用
        QTimer.singleShot(0, lambda: (
            hasattr(widget, "set_click_through") and widget.set_click_through(True)
        ))
        QTimer.singleShot(0, lambda: win_force_topmost(widget, True))
        QTimer.singleShot(0, lambda: raise_topmost_noactivate(widget, True))

        
         # ← 追加：ゲーム窓の最前面 Keep-Alive（タイマーより遅く）
        # if self._front_keepalive:
        #     try: self._front_keepalive.stop()
        #     except Exception: pass
        # self._front_keepalive = QTimer(self)
        # self._front_keepalive.timeout.connect(lambda: (widget.raise_(), win_force_topmost(widget, True)))
        # self._front_keepalive.start(1200)

        # あとはフェード
        steps = max(1, int(duration_ms / float(interval_ms)))
        self._target = float(end_opacity)
        self._step = (self._target - float(start_opacity)) / steps
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(int(interval_ms))


    def _tick(self):
        w = self._widget
        if not w:
            self.stop(); return
        op = float(w.windowOpacity()) + self._step
        if (self._step >= 0 and op >= self._target) or (self._step < 0 and op <= self._target):
            w.setWindowOpacity(self._target)
            self.stop()
            return
        w.setWindowOpacity(op)


    def finalize(self):
        if not self._widget:
            return
        self.stop()
        w = self._widget

        # 透過とTopMost系を完全解除
        try:
            make_click_through(w, False)  # ← WindowTransparentForInput/Tool/Frameless を外す
        except Exception:
            pass
        w.setAttribute(Qt.WA_TransparentForMouseEvents, False)

        # 念のためウィンドウフラグも明示修正（ToolやTransparentを確実に外す）
        f = w.windowFlags()
        f &= ~Qt.WindowTransparentForInput
        f &= ~Qt.Tool
        f &= ~Qt.FramelessWindowHint
        f |= Qt.Window | Qt.WindowTitleHint | Qt.WindowCloseButtonHint
        w.setWindowFlags(f)

        # 不透明化
        w.setWindowOpacity(1.0)

        # 独占フルスクリーンは使わず、ボーダレス全画面（または最大化相当）
        show_fullscreen_borderless(w)

        # 入力フォーカスを確実に取る
        activate_for_input(w)

        self._widget = None

        if self._front_keepalive:
            try: self._front_keepalive.stop()
            except Exception: pass
            self._front_keepalive = None


    def stop(self):
        if self._timer:
            try: self._timer.stop()
            except Exception: pass
        self._timer = None
    
    def start_whiteout_others(self, host_widget=None, *, host_screen=None,
                            include_host=False, start_opacity=0.0, end_opacity=0.7,
                            duration_ms=30000, interval_ms=200):
        self.stop_whiteout_others()

        screens = QGuiApplication.screens()
        if not screens:
            return
        # 親（タイマー用）を最初に決めておく
        p = self.parent()
        parent_for_timer = (p if isinstance(p, QWidget) else host_widget) or self

        # ★ ホスト画面は明示で受け取る（無い場合だけ推定）
        if host_screen is None and host_widget is not None:
            wh = host_widget.windowHandle()
            if wh and wh.screen():
                host_screen = wh.screen()
            else:
                center = host_widget.frameGeometry().center()
                host_screen = QGuiApplication.screenAt(center)
        if host_screen is None:
            host_screen = QGuiApplication.primaryScreen()

        steps = max(1, duration_ms // interval_ms)
        step = (float(end_opacity) - float(start_opacity)) / steps

        for sc in screens:
            if not include_host and sc is host_screen:
                continue

            ov = QWidget(None,
                    Qt.Window |
                    Qt.FramelessWindowHint |
                    Qt.WindowStaysOnTopHint |
                    Qt.WindowTransparentForInput     # ← クリック透過
            )
            ov.setAttribute(Qt.WA_TransparentForMouseEvents, True)  # ← 念のため（Qt版クリック透過）
            ov.setAttribute(Qt.WA_NativeWindow, True)
            ov.setAttribute(Qt.WA_ShowWithoutActivating, True)
            ov.setFocusPolicy(Qt.NoFocus)
            ov.setStyleSheet("background:#ffffff;")

            # まず仮表示でハンドル作る
            g = sc.geometry()
            ov.move(g.topLeft())
            ov.resize(g.size())
            ov.show()

            wh = ov.windowHandle()
            if wh and wh.screen() is not sc:
                wh.setScreen(sc)

            ov.hide()
            ov.setWindowOpacity(float(start_opacity))
            ov.showFullScreen()
            ov.raise_()
            win_force_topmost(ov, True)  

            self._whiteouts.append((ov, step, float(end_opacity)))

        if self._whiteouts:
            # ★ ここがポイント：QObject.parent() を呼ぶ（上書きしていないのでOK）
            p = self.parent()
            parent_for_timer = p if isinstance(p, QWidget) else host_widget
            self._white_timer = QTimer(parent_for_timer or self)
            self._white_timer.timeout.connect(self._tick_whiteouts)
            self._white_timer.start(interval_ms)
        if self._white_keepalive:
            try: self._white_keepalive.stop()
            except Exception: pass
            self._white_keepalive = None

        self._white_keepalive = QTimer(parent_for_timer)
        self._white_keepalive.timeout.connect(self._bump_whiteouts_on_top)
        self._white_keepalive.start(1000)  # 1秒に1回で十分
        
    def _bump_whiteouts_on_top(self):
        # 可視なら定期的に最前面へ
        for (ov, _, _) in list(self._whiteouts):
            try:
                if ov and ov.isVisible():
                    ov.raise_()
            except Exception:
                pass


    def _tick_whiteouts(self):
        keep = []
        for (ov, step, target) in self._whiteouts:
            if ov is None or not ov.isVisible():
                continue
            op = float(ov.windowOpacity()) + step
            # 目標到達でピタッと止める
            if (step >= 0 and op >= target - 1e-6) or (step < 0 and op <= target + 1e-6):
                ov.setWindowOpacity(target)
                keep.append((ov, step, target))
            else:
                ov.setWindowOpacity(op)
                keep.append((ov, step, target))
        self._whiteouts = keep
        # 全部到達したらタイマー停止（任意）
        if self._white_timer and all(abs(ov.windowOpacity() - tgt) < 1e-6 for (ov, _, tgt) in self._whiteouts):
            try: self._white_timer.stop()
            except Exception: pass
            self._white_timer = None

    def stop_whiteout_others(self):
        if self._white_timer:
            try: self._white_timer.stop()
            except Exception: pass
            self._white_timer = None
        for (ov, _, _) in self._whiteouts:
            try: ov.close()
            except Exception: pass
        self._whiteouts.clear()
        if self._white_keepalive:
            try: self._white_keepalive.stop()
            except Exception: pass
            self._white_keepalive = None


# ---- 試聴なしのシンプルな選曲UI ----
class SimpleSongSelectDialog(QDialog):
    """
    ・試聴なし
    ・左：曲一覧（.mid/.midi）
    ・右：難易度 / MIDI出力デバイス / 操作ボタン（OK・キャンセル・ファイル追加）
    """
    def __init__(self, parent=None, seed_dirs=None,
                 list_midi_output_devices_func=None,
                 pick_default_midi_out_id_func=None):
        super().__init__(parent)
        self.setWindowTitle("楽曲選択")
        self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint)
        self.setMinimumSize(720, 420)
        self.setModal(True)

        # 依存関数（外から注入：既存関数をそのまま使う）
        self._list_midi_outs = list_midi_output_devices_func
        self._pick_default_id = pick_default_midi_out_id_func

        root = QHBoxLayout(self)

        # 左：曲リスト
        self.list = QListWidget(self)
        self.list.itemDoubleClicked.connect(self.accept)  # ダブルクリックで確定
        root.addWidget(self.list, 2)

        # 右：コントロール
        right = QVBoxLayout()
        root.addLayout(right, 1)

        # 難易度
        self.diff = QComboBox(self)
        self.diff.addItems(["Easy", "Normal", "Hard"])
        right.addWidget(QLabel("難易度:", self))
        right.addWidget(self.diff)

        # MIDI出力デバイス選択
        self.out_combo = QComboBox(self)
        right.addWidget(QLabel("MIDI 出力:", self))
        self._id_by_index = []
        sel_index = 0
        outs = self._list_midi_outs() if self._list_midi_outs else []
        default_id = self._pick_default_id() if self._pick_default_id else -1
        for idx, (pid, pname) in enumerate(outs):
            self.out_combo.addItem(f"[{pid}] {pname}")
            self._id_by_index.append(pid)
            if pid == default_id:
                sel_index = idx
        if outs:
            self.out_combo.setCurrentIndex(sel_index)
        right.addWidget(self.out_combo)

        # 操作ボタン
        btn_add = QPushButton("ファイルを追加…", self)
        btn_ok = QPushButton("決定", self)
        btn_cancel = QPushButton("キャンセル", self)
        for b in (btn_add, btn_ok, btn_cancel):
            b.setMinimumHeight(40)
        right.addWidget(btn_add)
        right.addWidget(btn_ok)
        right.addWidget(btn_cancel)
        right.addStretch(1)

        # 初期リスト投入
        self._seen = set()
        for folder in (seed_dirs or []):
            if folder and os.path.isdir(folder):
                for name in os.listdir(folder):
                    if name.lower().endswith((".mid", ".midi")):
                        self._add_path(os.path.join(folder, name))

        # 結果フィールド
        self.selected_path = None
        self.selected_diff = "Normal"
        self.selected_out_id = default_id

        # イベント
        btn_add.clicked.connect(self._on_add_file)
        btn_ok.clicked.connect(self._on_ok)
        btn_cancel.clicked.connect(self.reject)

        # 最初の項目を選択状態に
        if self.list.count() > 0:
            self.list.setCurrentRow(0)

    def _add_path(self, p):
        if p and p not in self._seen:
            self._seen.add(p)
            self.list.addItem(p)

    def _current_out_id(self):
        if not self._id_by_index:
            return -1
        i = self.out_combo.currentIndex()
        if 0 <= i < len(self._id_by_index):
            return self._id_by_index[i]
        return -1

    def _on_add_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "MIDIファイルを選択", "", "MIDI Files (*.mid *.midi)"
        )
        if path:
            self._add_path(path)
            # 追加した曲を選択
            items = self.list.findItems(path, Qt.MatchExactly)
            if items:
                self.list.setCurrentItem(items[0])

    def _on_ok(self):
        item = self.list.currentItem()
        if not item:
            return
        self.selected_path = item.text()
        self.selected_diff = self.diff.currentText()
        self.selected_out_id = self._current_out_id()
        self.accept()

class FinishBreakWindow(QWidget):
    """休憩終了ボタン。on_resume を渡すと「ゲームを続ける」も表示する。"""
    def __init__(self, title, on_confirm, screen=None, parent=None, on_resume=None):
        super().__init__(parent)
        self._on_confirm = on_confirm
        self._on_resume = on_resume

        # 閉じると次へ進む手段がなくなるため、×は出さない
        self.setWindowTitle(title)
        self.setWindowFlags(
            Qt.Tool | Qt.CustomizeWindowHint | Qt.WindowTitleHint | Qt.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)

        lay = QVBoxLayout(self)
        btn = QPushButton("休憩終了（実行中の処理を停止）", self)
        btn.setStyleSheet("font-size: 24px; padding: 12px 16px;")
        btn.clicked.connect(self._handle_confirm)
        lay.addWidget(btn)

        self.resume_button = None
        if on_resume:
            self.resume_button = QPushButton("ゲームを続ける（画面を元に戻す）", self)
            self.resume_button.setStyleSheet("font-size: 18px; padding: 8px 16px;")
            self.resume_button.clicked.connect(self._handle_resume)
            lay.addWidget(self.resume_button)
        self.setFixedSize(420, 180 if on_resume else 120)

        # 表示位置：指定スクリーン右上
        g = (screen or QGuiApplication.primaryScreen()).availableGeometry()
        self.move(g.right() - self.width() - 12, g.top() + 12)

        # 念押しで最前面キープ（穏やかに）
        self._ontop = QTimer(self)
        self._ontop.setTimerType(Qt.VeryCoarseTimer)
        self._ontop.timeout.connect(self.raise_)
        self._ontop.start(1000)

    def _handle_confirm(self):
        # 先に閉じる（後続のダイアログを開いている間、ボタンを残さない）
        self.close()
        self._on_confirm()

    def _handle_resume(self):
        self.resume_button.hide()
        self.setFixedSize(420, 120)
        self._on_resume()

    def closeEvent(self, e):
        # Alt+F4 などでは閉じない
        if e.spontaneous():
            e.ignore()
            return
        self._ontop.stop()
        super().closeEvent(e)


class PomodoroGameLauncher(QWidget):
    def __init__(self):
        super().__init__()
        self.initUI()
                # 追加：初回の時間を保持
        self.initial_work_duration = None
        self.initial_rest_duration = None
        self._work_ended_at = None   # 作業タイマーが0になった時刻
        self._rest_ended_at = None   # 休憩タイマーが0になった時刻
        self.session_round = 0  # 何回目のセッションか
        self.enable_fade_on_break_end = True  # 残り1分で透明化するかどうか
        self.hide_timer_on_work = False   # 作業タイマーを隠した状態で始めるか
        self.hide_timer_on_break = False  # 休憩タイマーを隠した状態で始めるか
        self.timer_win = None
        self._runinfo = None        # 起動中のスクリプト / アプリ
        self._fade_started = False  # 今回の休憩で画面の透明化を始めたか
        self.preview=PreviewController(parent=self)
        
    def _shutdown_all(self):
        """終了時の後始末を一箇所に集約"""
        self._close_timer()
        # すべてのゲーム・プレビューを閉じる
        self._close_game_windows()

        for name in ('finish_break_win', 'white_cover'):
            w = getattr(self, name, None)
            if w:
                w.close()
                setattr(self, name, None)

        self.preview.stop_whiteout_others()
        # 起動中の外部プロセスがあれば終了
        self._stop_external()

    def _close_timer(self):
        if self.timer_win:
            self.timer_win.dismiss()
            self.timer_win = None

    def _open_timer(self, duration, on_finish, *, start_hidden, one_minute_cb=None):
        self._close_timer()
        self.timer_win = TimerWindow(
            duration,
            on_finish,
            on_manual_close=self._really_quit,
            screen=self._target_screen(),
            one_minute_cb=one_minute_cb,
            start_hidden=start_hidden,
        )
        self.timer_win.show_current()
        # ゲームや白画面の表示が落ち着いた後にも、もう一度前面へ
        for delay in (0, 80):
            QTimer.singleShot(delay, self._bring_timer_front)

    def _bring_timer_front(self):
        if self.timer_win:
            self.timer_win.bring_to_front()

    def _start_work_timer(self, finish_cb):
        self._open_timer(
            self.work_duration,
            lambda: self._on_work_timer_finish(finish_cb),
            start_hidden=self.hide_timer_on_work,
        )
        self.hide()

    def _start_rest_timer(self, one_minute_cb=None):
        self._open_timer(
            self.rest_duration,
            self.on_break_end,
            start_hidden=self.hide_timer_on_break,
            one_minute_cb=one_minute_cb,
        )

    def _stop_external(self):
        """起動中のスクリプト / アプリを停止し、結果を返す（なければ None）"""
        run, self._runinfo = self._runinfo, None
        return stop_external(run) if run else None
    # PomodoroGameLauncher 内（メソッドのどこかに追加）
    


    def _finish_break(self, stop):
        """休憩終了ボタンが押されたとき：超過した休憩時間を記録して停止処理へ"""
        if self._rest_ended_at is not None:
            overrun_rest = time.time() - self._rest_ended_at
            print(f"[Overrun] 休憩超過時間: {format_mmss(overrun_rest)}")
            self._rest_ended_at = None
        stop()

    def _notify_then_restart(self, text, duration_ms=2000):
        notice = QLabel(text)
        notice.setWindowFlags(Qt.WindowStaysOnTopHint)
        notice.setAlignment(Qt.AlignCenter)
        notice.setStyleSheet("font-size:18px;padding:10px;")
        notice.show()

        def finish_notice():
            notice.close()
            self.restart_cycle()
        QTimer.singleShot(duration_ms, finish_notice)

    def stop_runner(self):
        """休憩終了ボタンで呼ばれる：起動したスクリプト / アプリを停止"""
        target = "スクリプト" if self.mode == "スクリプト実行" else "アプリ"
        result = self._stop_external()
        if result == STOPPED:
            self._notify_then_restart(f"休憩終了！{target}を停止しました。")
        elif result == ALREADY_EXITED:
            self._notify_then_restart(
                f"休憩終了！起動した{target}のプロセスはすでに終了していました。\n"
                "画面が残っている場合は、手動で閉じてください。", 4000)
        else:
            self._notify_then_restart(
                f"{target}を停止できませんでした。手動で閉じてください。", 4000)
    def _select_app_or_exe(self):
        """
        mac: .app（バンドル）を選ぶ。Windows: .exe を選ぶ。
        戻り値: 選択されたパス or None
        """
        if sys.platform == "darwin":
            dlg = QFileDialog(self, "起動するアプリを選択")
            dlg.setDirectory("/Applications")
            dlg.setFileMode(QFileDialog.ExistingFile)       # .app を「ファイル」として選択
            dlg.setNameFilter("Applications (*.app)")
            dlg.setOption(QFileDialog.DontUseNativeDialog, False)
            if dlg.exec_():
                files = dlg.selectedFiles()
                if files:
                    return normalize_to_app_bundle(files[0])
            return None
        else:
            dlg = QFileDialog(self, "実行する EXEファイルを選択")
            dlg.setNameFilter("Executable Files (*.exe)")
            dlg.setWindowFlags(dlg.windowFlags() | Qt.WindowStaysOnTopHint)
            if dlg.exec_():
                files = dlg.selectedFiles()
                if files:
                    return files[0]
            return None


    def closeEvent(self, e):
        """×が押されたらアプリ全体を終了。コードからの close() は終了しない。"""
        if e.spontaneous():                # ユーザが×/Alt+F4/OS閉じる など
            self._shutdown_all()
            e.accept()
            QApplication.instance().quit() # ここで完全終了
        else:
            e.accept()                     # プログラム起因の close() は単に閉じるだけ
    
        
    def _close_game_windows(self):
        # プレビュー停止（残っていたら）
        if hasattr(self, 'preview') and self.preview:
            self.preview.stop()

        for name in ('game_window', 'tetris_window'):
            w = getattr(self, name, None)
            if w:
                try:
                    w.close()
                except Exception:
                    pass
            if hasattr(self, name):
                delattr(self, name)

        if hasattr(self, 'break_button_win'):
            try:
                self.break_button_win.close()
            except Exception:
                pass
            delattr(self, 'break_button_win')
            

    # 大きめの整数入力ダイアログ
    def _big_get_int(self, title, label, default=0, minimum=0, maximum=999, step=1):
        dlg = QInputDialog(self)
        dlg.setWindowFlags(dlg.windowFlags() | Qt.WindowStaysOnTopHint)
        dlg.setInputMode(QInputDialog.IntInput)
        dlg.setWindowTitle(title)
        dlg.setLabelText(label)
        dlg.setIntRange(minimum, maximum)
        dlg.setIntStep(step)
        dlg.setIntValue(default)

        # 約2倍サイズ＆フォント
        dlg.resize(480, 220)
        dlg.setStyleSheet("""
            QInputDialog { font-size: 24px; }
            QLabel       { font-size: 28px; }
            QSpinBox     { font-size: 28px; min-height: 44px; min-width: 140px; }
            QPushButton  { font-size: 24px; padding: 8px 16px; }
        """)

        ok = dlg.exec_()
        return dlg.intValue(), bool(ok)

    def _big_get_item(self, title, label, items, current_index=0, editable=False):

        dlg = QInputDialog(self)
        dlg.setWindowFlags(dlg.windowFlags() | Qt.WindowStaysOnTopHint)
        dlg.setWindowTitle(title)
        dlg.setLabelText(label)

        # コンボボックスを使うモードにする（内部的には TextInput 扱い）
        dlg.setInputMode(QInputDialog.TextInput)
        dlg.setOption(QInputDialog.UseListViewForComboBoxItems, True)
        dlg.setComboBoxItems(items)
        dlg.setComboBoxEditable(editable)

        # ここがポイント：既定値はインデックスではなく「文字列」で指定する
        if 0 <= current_index < len(items):
            dlg.setTextValue(items[current_index])
        elif items:
            dlg.setTextValue(items[0])
        else:
            dlg.setTextValue("")

        # 大きめサイズ＆フォント
        dlg.resize(520, 300)
        dlg.setStyleSheet("""
            QInputDialog { font-size: 24px; }
            QLabel       { font-size: 28px; }
            QComboBox    { font-size: 28px; min-height: 44px; min-width: 280px; }
            QListView    { font-size: 28px; }
            QPushButton  { font-size: 24px; padding: 8px 16px; }
        """)

        ok = dlg.exec_()
        return dlg.textValue(), bool(ok)
    # 画面選択の補助（ランチャーのメソッドとして）
    def _target_screen(self):
        h = self.windowHandle()
        s = h.screen() if h else None
        if not s:
            s = QGuiApplication.screenAt(QCursor.pos())
        return s or QGuiApplication.primaryScreen()
    # PomodoroGameLauncher 内に追加
    def _start_return_to_work_fade(self, remaining_sec=60):
        # どのウィンドウをフェードさせるか（音ゲー優先、なければテトリス）
        w = getattr(self, 'game_window', None) or getattr(self, 'tetris_window', None)
        if not w:
            return

        self._fade_started = True

        # 残り時間が60秒未満なら、その分だけでフェード（割り込み再生でもOK）
        duration_ms = max(1, int(remaining_sec) * 1000)

        scr = self._target_screen()
        # 1.0 → 0.1 へ ふわっと透明化。入力は作業側へ通す（True）。
        self.preview.start(
            w,
            start_opacity=float(w.windowOpacity()) if w.isVisible() else 1.0,
            end_opacity=0.1,
            duration_ms=duration_ms,
            interval_ms=200,
            fullscreen=True,
            screen=scr,
            input_through=True
        )
            # ★ 追加：フェード開始直後にタイマーを“二段”で最前へ押し上げ
        for delay in (0, 80):
            QTimer.singleShot(delay, self._bring_timer_front)


    def initUI(self):
        self.setWindowTitle('ブレイクゲート ― 作業・休憩・モード選択')
        self.resize(600, 460)

        layout = QVBoxLayout()

        # タイトル
        title_label = QLabel('ブレイクゲート', self)
        title_label.setAlignment(Qt.AlignCenter)
        title_label.setStyleSheet("font-size: 36px; font-weight: bold; padding: 8px;")
        layout.addWidget(title_label)

        self.start_button = QPushButton('作業・休憩時間とモード選択', self)
        self.start_button.setStyleSheet("font-size: 28px; padding: 12px;")
        self.start_button.clicked.connect(self.setup_session)
        layout.addWidget(self.start_button)

        # ★ 操作ガイド（アプリ内チュートリアル）
        guide_label = QLabel(
            "■ あそびかた\n"
            "  1. 上のボタンから作業/休憩時間と休憩中のモードを設定\n"
            "  2. 作業タイマー終了後、右上の［休憩を開始する］を押す\n"
            "  3. 選んだモード（ミニゲーム等）が全画面で起動\n"
            "  4. 休憩終了が近づくと画面が透過し、作業へ戻れます\n"
            "  ※ タイマーは［隠す］で消し、［⏱］でいつでも再表示できます\n"
            "\n"
            "■ 操作キー\n"
            "  ・音楽ゲーム : D / F / J / K（4レーン）\n"
            "  ・テトリス   : ←→ 移動 / A・S 回転 / ↑ ハード / ↓ ソフト\n"
            "\n"
            "■ 注意\n"
            "  「スクリプト実行 / アプリ・EXE実行」モードでは、中断できない\n"
            "  処理の実行中に［休憩終了］を押さないでください。",
            self
        )
        guide_label.setStyleSheet(
            "font-size: 14px; padding: 12px; background: #f4f7fb;"
            "border: 1px solid #c8d2e0; border-radius: 6px;"
        )
        guide_label.setWordWrap(True)
        layout.addWidget(guide_label)

        self.setLayout(layout)
        # ★追加：キャンセル時に初期画面へ戻す共通処理
    def _cancel_to_home(self):
        # 一時状態をクリア（残っていても害はないけど念のため）
        for attr in ('mode','work_duration','rest_duration','midi_path','script_path','app_path'):
            if hasattr(self, attr):
                try:
                    delattr(self, attr)
                except Exception:
                    pass
        # ランチャーを前面に出す
        self.show()
        self.raise_()
        self.activateWindow()

    def setup_session(self):
        self._close_game_windows()

        # 時間入力
        # work_min, ok1 = QInputDialog.getInt(... を置き換え）
        work_min, ok1 = self._big_get_int('作業時間（分）', '作業時間（分）:', 0, 0, 180, 1)
        if not ok1: self._cancel_to_home(); return

        work_sec, ok2 = self._big_get_int('作業時間（秒）', '作業時間（秒）:', 1, 0, 59, 1)
        if not ok2: self._cancel_to_home(); return

        rest_min, ok3 = self._big_get_int('休憩時間（分）', '休憩時間（分）:', 5, 0, 180, 1)
        if not ok3: self._cancel_to_home(); return

        rest_sec, ok4 = self._big_get_int('休憩時間（秒）', '休憩時間（秒）:', 0, 0, 59, 1)
        if not ok4: self._cancel_to_home(); return

        self.work_duration = work_min * 60 + work_sec
        self.rest_duration = rest_min * 60 + rest_sec
        
                # ★ここで初回の時間を保存
        #if self.session_round == 0:
        self.initial_work_duration = self.work_duration
        self.initial_rest_duration = self.rest_duration
        self.session_round += 1
        
        # ★追加：残り1分で透明化するかどうかを選択
        fade_choice, ok_fade = self._big_get_item(
            "透明化設定", "休憩終了1分前にウィンドウを透明にしますか？",
            ["透明にする", "透明にしない"],
            0, False
        )
        if not ok_fade: self._cancel_to_home(); return
        self.enable_fade_on_break_end = (fade_choice == "透明にする")

        # タイマーを隠して始めるか（開始後も［隠す］/［⏱］でいつでも切り替え可能）
        timer_choices = [
            "作業中も休憩中も表示する",
            "作業中だけ隠す",
            "休憩中だけ隠す",
            "作業中も休憩中も隠す",
        ]
        current = int(self.hide_timer_on_work) + 2 * int(self.hide_timer_on_break)
        timer_choice, ok_timer = self._big_get_item(
            "タイマー表示設定",
            "タイマーの表示（途中でも切り替えられます）",
            timer_choices, current, False
        )
        if not ok_timer: self._cancel_to_home(); return
        selected = timer_choices.index(timer_choice)
        self.hide_timer_on_work = selected in (1, 3)
        self.hide_timer_on_break = selected in (2, 3)
        
       # ↓↓↓ 以下は「モード選択＆ファイル選択」部分を関数化して呼ぶように変更
        finish_cb = self._choose_mode_and_target()
        if not finish_cb:
            self._cancel_to_home(); return

        self._start_work_timer(finish_cb)

    def _on_work_timer_finish(self, cb):
        # 作業タイマーが0になった瞬間の時刻を記録
        self._work_ended_at = time.time()
        cb()  # 既存の後続処理（曲選択UIや break ボタン表示など）

    def _choose_mode_and_target(self):
        # モード選択（キャンセルなら None 返す）
        # mode, ok_mode = QInputDialog.getItem(... を置き換え）
        mode, ok_mode = self._big_get_item(
            "モード選択", "休憩後に何をしたい？",
            ["音楽ゲーム", "テトリス", "スクリプト実行", "アプリ/EXE実行", "ホワイトアウト"],
            0, False
        )
        if not ok_mode: return None
        self.mode = mode


        if self.mode == "音楽ゲーム":
            # 曲選択ダイアログを開く
            seed = [
                os.path.join(os.path.dirname(__file__), "music"),
                os.path.join(os.getcwd(), "music")
            ]
            dlg = SimpleSongSelectDialog(
                    parent=self,
                    seed_dirs=seed,
                    list_midi_output_devices_func=list_midi_output_devices,
                    pick_default_midi_out_id_func=pick_default_midi_out_id
            )
            if dlg.exec_() != QDialog.Accepted:
                return None
            if not dlg.selected_path:
                return None

            self.midi_path = dlg.selected_path
            self.difficulty = dlg.selected_diff  # ← 取得
            self.midi_out_id = dlg.selected_out_id  # ← 追加保持
            return self.start_game_preview

        elif self.mode == "テトリス":
            return self.start_tetris

        elif self.mode == "スクリプト実行":
            self.python_command = find_python_command()
            if not self.python_command:
                box = QMessageBox(
                    QMessageBox.Warning, "Python が見つかりません",
                    "スクリプト実行には Python のインストールが必要です。\n"
                    "インストール時に「Add Python to PATH」を有効にしてください。",
                    QMessageBox.Ok, self)
                box.setWindowFlags(box.windowFlags() | Qt.WindowStaysOnTopHint)
                box.exec_()
                return None
            dlg = QFileDialog(self, "実行する Python スクリプトを選択")
            dlg.setNameFilter("Python Files (*.py)")
            dlg.setWindowFlags(dlg.windowFlags() | Qt.WindowStaysOnTopHint)
            if dlg.exec_():
                files = dlg.selectedFiles()
                if not files: return None
                self.script_path = files[0]
            else:
                return None
            return self.prepare_runner_break 
        elif self.mode == "ホワイトアウト":
            return self.prepare_white_only

        elif self.mode == "アプリ/EXE実行":
            chosen = self._select_app_or_exe()
            if not chosen:
                return None
            self.app_path = chosen
            return self.prepare_runner_break
        
        # PomodoroGameLauncher 内
    def _really_quit(self):
        self._shutdown_all()
        QApplication.instance().quit()

    def prepare_runner_break(self):
        # 念のため既存のプレビュー/白オーバーレイ/ゲーム窓は閉じる
        try:
            self.preview.stop_whiteout_others()
        except Exception:
            pass
        self._close_game_windows()

        scr = self._target_screen()
        self.break_button_win = BreakButtonWindow(
            self.start_break_timer,      # 押されたら休憩開始へ
            on_manual_close=self._really_quit,
            screen=scr,
            parent=self
        )
        self.break_button_win.show()
        self.break_button_win.raise_()

        
    def _prompt_next_session(self):
        # 初回時間が無ければ通常のセットアップへ
        if self.initial_work_duration is None or self.initial_rest_duration is None:
            self.setup_session(); return

        choice, ok = self._big_get_item(
            "次のセッション", "どうしますか？",
            ["同じ時間でもう一度", "時間を再入力", "終了"], 0, False
        )
        if not ok or choice == "終了":
            self._really_quit()
            return

        if choice.startswith("同じ時間"):
            # 初回の時間をそのまま使用。モード/ファイルは選ばせる
            self.work_duration = self.initial_work_duration
            self.rest_duration = self.initial_rest_duration

            finish_cb = self._choose_mode_and_target()
            if not finish_cb:
                self._cancel_to_home(); return

            self._start_work_timer(finish_cb)
        else:
            # 時間を再入力（最初から）
            self.setup_session()
    def start_game_preview(self):
        self._close_game_windows()
        try:
            pygame.midi.quit()
        except Exception:
            pass
        out_id = getattr(self, "midi_out_id", pick_default_midi_out_id())
        self.game_window = MidiGame(
            self.midi_path,
            preview_mode=False,
            difficulty=self.difficulty,
            midi_out_id=out_id,
        )

        scr = self._target_screen()  # ★ ランチャーのいる画面
        # プレビュー（全画面・フェード）
        self.preview.start(self.game_window, fullscreen=True,screen=scr)
    # ★ ゲーム以外のすべての画面を白でフェード
        self.preview.start_whiteout_others(self.game_window,  host_screen=scr,include_host=False,)
        scr = self._target_screen()

        self.break_button_win = BreakButtonWindow(
            self.start_break_timer,
            on_manual_close=self._really_quit,
            screen=scr,                 # ← これ追加
            parent=self                 # （任意）親つけると管理が安定
        )
        self.break_button_win.show()
        self.break_button_win.raise_()    # タイマーを前面へ
        

        
    def start_tetris(self):
        self._close_game_windows()
        # ここを preview_mode=False に
        self.tetris_window = TetrisGame(preview_mode=False)
        # self.tetris_window.showFullScreen()
        scr = self._target_screen()  # ★ ランチャーのいる画面
        # プレビュー（全画面・フェード）
        self.preview.start(self.tetris_window, fullscreen=True,screen=scr)
        # ★ ゲーム以外のすべての画面を白でフェード
        self.preview.start_whiteout_others(self.tetris_window,  host_screen=scr,include_host=False,)
        scr = self._target_screen()

        self.break_button_win = BreakButtonWindow(
            self.start_break_timer,
            on_manual_close=self._really_quit,
            screen=scr,                 # ← これ追加
            parent=self                 # （任意）親つけると管理が安定
        )
        self.break_button_win.show()
        self.break_button_win.raise_()
    def prepare_white_only(self):
        """ゲーム無しの白カバー専用モード：まずは『休憩を開始する』ボタンだけ出す"""
        try:
            self.preview.stop_whiteout_others()
        except Exception:
            pass
        self._close_game_windows()

        scr = self._target_screen()
        self.break_button_win = BreakButtonWindow(
            self.start_white_session,         # ← 押されたら白カバー＋休憩タイマー開始
            on_manual_close=self._really_quit,
            screen=scr,
            parent=self
        )
        self.break_button_win.show()
        self.break_button_win.raise_()
    def start_white_session(self):
        """休憩ボタンが押された後：作業超過のprint→白カバー表示→休憩タイマー開始"""
        # 作業超過時間のprint（mm:ss）
        if self._work_ended_at is not None:
            overrun_work = time.time() - self._work_ended_at
            print(f"[Overrun] 作業超過時間: {format_mmss(overrun_work)}")
            self._work_ended_at = None

        # 既存の白オーバーレイを消しておく
        try:
            self.preview.stop_whiteout_others()
        except Exception:
            pass

        # 画面を真っ白で覆う（クラス不要のインライン実装）
        scr = self._target_screen()
        self.white_cover = QWidget(
            None,
            Qt.Window | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
            | Qt.WindowDoesNotAcceptFocus  # クリックされてもタイマーより前に出ない
        )
        self.white_cover.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.white_cover.setFocusPolicy(Qt.NoFocus)
        self.white_cover.setStyleSheet("background:#ffffff;")
        g = scr.geometry()
        self.white_cover.setGeometry(g)
        self.white_cover.showFullScreen()
        self.white_cover.raise_()
        win_force_topmost(self.white_cover, True)
            # ★ ここを追加：他モニターも一発で白！(100%・即時)
        self.preview.start_whiteout_others(
            host_widget=self.white_cover,   # これ基準で“他の画面”を判定
            host_screen=scr,
            include_host=False,
            start_opacity=1.0,
            end_opacity=1.0,
            duration_ms=1,
            interval_ms=50
        )

        # 休憩タイマー（終了時 on_break_end → 確認ダイアログへ）
        self._start_rest_timer()


    # start_break_timer の中では既存の enable_interaction を呼んでいるので
    # テトリスも同様に操作可能になります


    def _make_game_playable(self):
        """ゲームを不透明な全画面に戻し、キー入力できるようにする"""
        self.preview.finalize()
        host = getattr(self, 'game_window', None) or getattr(self, 'tetris_window', None)
        if host is not None:
            win_force_topmost(host, False)
            host.enable_interaction()
            focus_window_soft(host)
        return host

    def start_break_timer(self):
        if self._work_ended_at is not None:
            overrun_work = time.time() - self._work_ended_at
            print(f"[Overrun] 作業超過時間: {format_mmss(overrun_work)}")
            self._work_ended_at = None
        self._fade_started = False

        if self.mode in ('スクリプト実行', 'アプリ/EXE実行'):
            # 先に休憩ボタンを閉じる
            if getattr(self, 'break_button_win', None):
                self.break_button_win.close()
            try:
                if self.mode == 'スクリプト実行':
                    self._runinfo = launch_script(self.python_command, self.script_path)
                else:
                    self._runinfo = launch_app(self.app_path)
            except OSError as e:
                self._notify_then_restart(f"起動に失敗しました: {e}", 2500)
                return
            self._start_rest_timer()
            return

        # プレビュー終了→操作可へ
        host = self._make_game_playable()

        # 他モニターを“即”100%白に（フェードなし）
        self.preview.start_whiteout_others(
            host_widget=host,
            include_host=False,
            start_opacity=1.0,
            end_opacity=1.0,
            duration_ms=1,
            interval_ms=50
        )
        self._start_rest_timer(
            self._start_return_to_work_fade if self.enable_fade_on_break_end else None)


    def on_break_end(self):
        self._rest_ended_at = time.time()

        title = "休憩終了"
        on_resume = None
        if self.mode in ("スクリプト実行", "アプリ/EXE実行"):
            stop = self.stop_runner
        elif self.mode == "ホワイトアウト":
            stop = self.stop_white_only
        else:
            # ゲームは自動では閉じず、遊び続けられるようにする。
            # 透明化済みなら作業へ戻っている可能性があるため、勝手には画面を戻さず
            # 「ゲームを続ける」が押されたときだけ戻す。
            self.preview.stop_whiteout_others()
            title = "休憩終了（ゲームを閉じる）"
            stop = self.stop_game
            if self._fade_started:
                on_resume = self._make_game_playable

        self.finish_break_win = FinishBreakWindow(
            title,
            on_confirm=lambda: self._finish_break(stop),
            screen=self._target_screen(),
            parent=self,
            on_resume=on_resume,
        )
        self.finish_break_win.show()

    def stop_game(self):
        """休憩終了ボタンで呼ばれる：ゲームウィンドウを閉じる"""
        self._close_game_windows()
        self._notify_then_restart("休憩終了！ゲームを閉じました。", 1500)

        
        
    # PomodoroGameLauncher 内に追加
    def stop_white_only(self):
        """休憩終了ボタンで呼ばれる：すべての白画面を閉じる"""
        self.preview.stop_whiteout_others()
        if self.white_cover:
            self.white_cover.close()
        self.white_cover = None
        self._notify_then_restart("休憩終了！白画面を閉じました。", 1500)


    def restart_cycle(self):
        """セッションを再設定するヘルパー（必要に応じて外部からも呼べます）"""
         # ここで次の動きを選択
        self._prompt_next_session()
    
class TimerWindow(QWidget):
    """残り時間の表示。
    隠している間も計測は続け、代わりに再表示用の小さなボタン（別ウィンドウ）を出す。
    ※ bring_front_noactivate は隠れたウィンドウも表示してしまう（SWP_SHOWWINDOW）ため、
       表示や前面化は必ず show_current() / bring_to_front() を通す。"""

    def __init__(self, duration, on_finish=None, on_manual_close=None, screen=None,
                 parent=None, one_minute_cb=None, start_hidden=False):
        super().__init__(parent)
        self.duration = duration
        self.on_finish = on_finish
        self.on_manual_close = on_manual_close
        self._screen = screen or QGuiApplication.primaryScreen()
        self._closing_programmatically = False
        self._one_minute_cb = one_minute_cb
        self._one_minute_fired = False
        self.start_time = time.time()

        self._time_hidden = start_hidden
        self._init_ui()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.update_timer)
        self.timer.start(1000)

    def _init_ui(self):
        # WindowDoesNotAcceptFocus: ボタンを押しても作業中のアプリやゲームの入力を奪わない
        self.setWindowFlags(
            Qt.Window | Qt.WindowStaysOnTopHint | Qt.WindowTitleHint
            | Qt.WindowCloseButtonHint | Qt.WindowDoesNotAcceptFocus
        )
        self.setWindowTitle("ブレイクゲート")
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)  # 表示してもフォーカスは奪わない
        self.setFocusPolicy(Qt.NoFocus)

        self.label = QLabel("", self)
        self.label.setAlignment(Qt.AlignCenter)
        self.label.setStyleSheet("font-size: 48px;")
        self._show_remaining(self.duration)

        self.hide_button = QPushButton("隠す", self)
        self.hide_button.setStyleSheet("font-size: 16px; padding: 6px 10px;")
        self.hide_button.setFocusPolicy(Qt.NoFocus)
        self.hide_button.clicked.connect(lambda: self.set_time_hidden(True))

        layout = QHBoxLayout(self)
        layout.addWidget(self.label, 1)
        layout.addWidget(self.hide_button)

        # 画面右上に表示（マージン10px）
        self.setFixedSize(400, 120)
        g = self._screen.availableGeometry()
        self.move(g.right() - self.width() - 10, g.top() + 10)

        # 隠している間だけ出す、再表示用のボタン
        self.show_button = QPushButton("⏱")
        self.show_button.setWindowFlags(
            Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
            | Qt.WindowDoesNotAcceptFocus
        )
        self.show_button.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.show_button.setAttribute(Qt.WA_AlwaysShowToolTips, True)
        self.show_button.setFocusPolicy(Qt.NoFocus)
        self.show_button.setToolTip("タイマーを表示")
        self.show_button.setStyleSheet("font-size: 22px; padding: 0;")
        self.show_button.setWindowOpacity(0.6)
        self.show_button.setFixedSize(44, 44)
        self.show_button.clicked.connect(lambda: self.set_time_hidden(False))

    def set_time_hidden(self, hidden):
        """残り時間の表示 / 非表示を切り替える（計測には影響しない）"""
        self._time_hidden = hidden
        self.show_current()

    def show_current(self):
        """現在の設定に合わせて、タイマーか再表示用ボタンのどちらかを出す"""
        if self._time_hidden:
            # タイマーを移動していた場合は、移動先の画面にボタンを出す
            screen = (
                QGuiApplication.screenAt(self.frameGeometry().center()) or self._screen
            )
            g = screen.availableGeometry()
            # 最大化したウィンドウの×ボタンに重ならないよう、少し下に置く
            self.show_button.move(g.right() - self.show_button.width() - 4, g.top() + 60)
            self.show_button.show()
            self.hide()
        else:
            self.show()
            self.show_button.hide()
        self.bring_to_front()

    def bring_to_front(self):
        """表示中の方だけを、フォーカスを奪わずに最前面へ"""
        for w in (self, self.show_button):
            if w.isVisible():
                bring_front_noactivate(w)

    def _show_remaining(self, remaining):
        minutes, seconds = divmod(max(0, remaining), 60)
        self.label.setText(f"{minutes:02}:{seconds:02}")

    def update_timer(self):
        elapsed = int(time.time() - self.start_time)
        remaining = self.duration - elapsed

        # 残り1分になった瞬間に一度だけ呼ぶ（60秒未満の休憩なら即呼ぶ）
        if (not self._one_minute_fired) and (remaining <= 60):
            self._one_minute_fired = True
            if callable(self._one_minute_cb):
                try:
                    self._one_minute_cb(max(remaining, 0))  # 残り秒数を渡す
                except Exception:
                    pass

        if remaining <= 0:
            self.dismiss()
            if self.on_finish:
                self.on_finish()
            return
        self._show_remaining(remaining)
        # 全画面の白画面やゲームに隠れて、再表示ボタンが押せなくなるのを防ぐ
        self.bring_to_front()

    def dismiss(self):
        """アプリ側から閉じる（アプリは終了しない）"""
        self._closing_programmatically = True
        self.timer.stop()
        self.show_button.close()
        self.close()

    def closeEvent(self, e):
        super().closeEvent(e)
        if not self._closing_programmatically:
            self._closing_programmatically = True
            self.timer.stop()
            self.show_button.close()
            if self.on_manual_close:
                self.on_manual_close()
            else:
                QApplication.quit()

class BreakButtonWindow(QWidget):
    def __init__(self, start_break_callback,on_manual_close=None,screen=None,parent=None):
        super().__init__(parent)
        self._screen = screen  # ★ 追加
        # 常に最前面に表示
        self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.on_manual_close = on_manual_close  # ← 追加: 手動クローズ時の処理（クリーンアップ→終了）
        # ボタン作成＆サイズ固定
        self.button = QPushButton('休憩を開始する', self)
        self.button.clicked.connect(start_break_callback)
        self.button.clicked.connect(self.close)
        self.button.setStyleSheet("""
            font-size: 28px;      /* ここで大きさ調整。32px 等にしてもOK *//* ボタンの余白も広げる */
        """)
        self.button.resize(300, 100)
        self.setFixedSize(self.button.size())

        # ★ 指定スクリーンの右上へ
        scr = self._screen or (self.parent().windowHandle().screen() if self.parent() and self.parent().windowHandle() else None)
        scr = scr or QGuiApplication.primaryScreen()
        g = scr.availableGeometry()
        self.move(g.right() - self.width() - 10, g.top() + 10)

    def showEvent(self, e):
        super().showEvent(e)
        self.raise_()
        win_force_topmost(self, True)   # ← これも追加


    def closeEvent(self, e):
        if e.spontaneous():
            if callable(self.on_manual_close):
                self.on_manual_close()
            else:
                QApplication.quit()
        super().closeEvent(e)

if __name__ == '__main__':
    app = QApplication(sys.argv) # ← 追加
    app.setQuitOnLastWindowClosed(False)
    launcher = PomodoroGameLauncher()
    launcher.show()
    sys.exit(app.exec_())
