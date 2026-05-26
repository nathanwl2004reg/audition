from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import re
import struct
from typing import Literal

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QIcon, QKeySequence, QPainter, QPen, QShortcut
from PySide6.QtMultimedia import QAudioDecoder, QAudioFormat, QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtSvgWidgets import QSvgWidget
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLayout,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QPushButton,
    QScrollArea,
    QSlider,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

try:
    from mutagen import File as MutagenFile
except ImportError:
    MutagenFile = None

try:
    from tinytag import TinyTag
except ImportError:
    TinyTag = None

PlaybackMode = Literal["stopped", "video_preview", "song_preview", "sync"]
PendingAction = Literal["video_preview", "song_preview", "sync", "resume"] | None

AUDIO_EXTENSIONS = {
    ".aac",
    ".flac",
    ".m4a",
    ".mp3",
    ".ogg",
    ".opus",
    ".wav",
    ".webm",
}
ALL_GENRES_LABEL = "All Genres"
UNKNOWN_GENRE_LABEL = "Unknown"
ALL_TRACKS_VIEW_LABEL = "All Songs"
POSSIBILITIES_VIEW_LABEL = "Possibilities Only"
GENRE_SPLIT_PATTERN = re.compile(r"[;,/]")
KNOWN_GENRE_TAG_NAMES = {
    "genre",
    "tcon",
    "wm/genre",
    "\xa9gen",
    "----:com.apple.itunes:genre",
}
PLAYBACK_END_GUARD_MS = 250
SYNC_START_SETTLE_MS = 75
SYNC_START_VERIFY_MS = 200
SYNC_START_MAX_RETRIES = 1
WAVEFORM_CHUNK_FRAME_COUNT = 24
WAVEFORM_SAMPLES_PER_SECOND = 240
WAVEFORM_PRELOAD_RADIUS = 3
VIDEO_FILTER = (
    "Video Files (*.mp4 *.mov *.mkv *.avi *.m4v *.webm *.wmv);;"
    "All Files (*)"
)
READY_MEDIA_STATUSES = {
    QMediaPlayer.MediaStatus.LoadedMedia,
    QMediaPlayer.MediaStatus.BufferedMedia,
}


@dataclass(frozen=True)
class Track:
    path: Path
    relative_label: str
    genres: tuple[str, ...]

    @property
    def genre_label(self) -> str:
        return ", ".join(self.genres)


@dataclass
class WaveformDecodeJob:
    track: Track
    foreground: bool
    peaks: list[float]
    chunk_peak: float = 0.0
    chunk_energy_sum: float = 0.0
    chunk_frame_count: int = 0


def format_ms(milliseconds: int) -> str:
    safe_ms = max(0, int(milliseconds))
    total_seconds = safe_ms // 1000
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


class SongWaveformWidget(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._peaks: list[float] = []
        self._status_text = "Choose a song to view its waveform."
        self._duration_ms = 0
        self._playhead_ms = 0
        self._offset_ms = 0
        self._display_ceiling = 1.0
        self.setMinimumHeight(72)

    def clear_waveform(self, status_text: str) -> None:
        self._peaks = []
        self._status_text = status_text
        self._duration_ms = 0
        self._playhead_ms = 0
        self._offset_ms = 0
        self._display_ceiling = 1.0
        self.update()

    def set_waveform(self, peaks: list[float], status_text: str = "") -> None:
        self._peaks = peaks
        self._status_text = status_text
        self._display_ceiling = self._compute_display_ceiling(peaks)
        self.update()

    def set_positions(self, playhead_ms: int, duration_ms: int, offset_ms: int) -> None:
        self._duration_ms = max(0, duration_ms)
        self._playhead_ms = max(0, min(playhead_ms, self._duration_ms)) if self._duration_ms else 0
        self._offset_ms = max(0, min(offset_ms, self._duration_ms)) if self._duration_ms else 0
        self.update()

    def paintEvent(self, _event) -> None:  # type: ignore[override]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.fillRect(self.rect(), QColor("#0d121a"))

        draw_rect = self.rect().adjusted(8, 8, -8, -8)
        if draw_rect.width() <= 0 or draw_rect.height() <= 0:
            return

        painter.setPen(QPen(QColor("#202b3d"), 1))
        painter.drawRoundedRect(draw_rect, 12, 12)

        if not self._peaks:
            painter.setPen(QColor("#7e8aa2"))
            painter.drawText(draw_rect, Qt.AlignCenter | Qt.TextWordWrap, self._status_text)
            return

        bars = self._resample_peaks(draw_rect.width())
        center_y = draw_rect.center().y()
        painter.setPen(QPen(QColor("#7f9eff"), 1))
        usable_half_height = max(1, int(draw_rect.height() * 0.44))

        for index, peak in enumerate(bars):
            x = draw_rect.left() + index
            scaled_peak = min(peak / self._display_ceiling, 1.0)
            amplitude = max(1, int(scaled_peak * usable_half_height))
            painter.drawLine(x, center_y - amplitude, x, center_y + amplitude)

        if self._duration_ms > 0:
            offset_x = draw_rect.left() + int(draw_rect.width() * self._offset_ms / self._duration_ms)
            playhead_x = draw_rect.left() + int(draw_rect.width() * self._playhead_ms / self._duration_ms)

            painter.setPen(QPen(QColor("#d3af70"), 2))
            painter.drawLine(offset_x, draw_rect.top(), offset_x, draw_rect.bottom())

            painter.setPen(QPen(QColor("#fbf7ef"), 2))
            painter.drawLine(playhead_x, draw_rect.top(), playhead_x, draw_rect.bottom())

    def _resample_peaks(self, width: int) -> list[float]:
        if width <= 0 or not self._peaks:
            return []

        if len(self._peaks) <= width:
            result = [0.0] * width
            step = width / len(self._peaks)
            for index, peak in enumerate(self._peaks):
                target_index = min(width - 1, int(index * step))
                result[target_index] = max(result[target_index], peak)
            return result

        result: list[float] = []
        for pixel in range(width):
            start_index = int(pixel * len(self._peaks) / width)
            end_index = max(start_index + 1, int((pixel + 1) * len(self._peaks) / width))
            result.append(max(self._peaks[start_index:end_index]))
        return result

    def _compute_display_ceiling(self, peaks: list[float]) -> float:
        active_peaks = sorted(peak for peak in peaks if peak > 0.001)
        if not active_peaks:
            return 1.0
        percentile_index = min(len(active_peaks) - 1, int(len(active_peaks) * 0.98))
        return max(0.05, active_peaks[percentile_index])


class AudioAuditionWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Audio Audition")
        self.setWindowIcon(QIcon(str(Path(__file__).parent / "static" / "logo-mark.svg")))
        self.resize(1320, 860)

        self.video_path: Path | None = None
        self.video_ready = False
        self.audio_ready = False
        self.all_tracks: list[Track] = []
        self.tracks: list[Track] = []
        self.possible_track_paths: set[Path] = set()
        self.song_offset_by_path_ms: dict[Path, int] = {}
        self.current_track_index = -1
        self.playback_mode: PlaybackMode = "stopped"
        self.pending_action: PendingAction = None
        self._scrubbing_video = False
        self._scrubbing_song_playhead = False
        self._pending_song_offset_ms = 0
        self._requested_song_preview_position_ms: int | None = None
        self._pending_resume_video_position_ms = 0
        self._pending_resume_song_position_ms = 0
        self._pending_sync_start_scheduled = False
        self._sync_start_token = 0
        self._sync_start_retry_count = 0
        self._foreground_waveform_decoder: QAudioDecoder | None = None
        self._foreground_waveform_job: WaveformDecodeJob | None = None
        self._preload_waveform_decoder: QAudioDecoder | None = None
        self._preload_waveform_job: WaveformDecodeJob | None = None
        self._waveform_cache: dict[Path, list[float]] = {}
        self._waveform_preload_queue: list[Path] = []
        self._track_lookup: dict[Path, Track] = {}
        self._waveform_retry_counts: dict[Path, int] = {}
        self.space_shortcut: QShortcut | None = None
        self.previous_track_shortcut: QShortcut | None = None
        self.next_track_shortcut: QShortcut | None = None

        self.video_player = QMediaPlayer(self)
        self.video_audio_output = QAudioOutput(self)
        self.video_player.setAudioOutput(self.video_audio_output)
        self.video_audio_output.setVolume(1.0)

        self.music_player = QMediaPlayer(self)
        self.music_audio_output = QAudioOutput(self)
        self.music_player.setAudioOutput(self.music_audio_output)
        self.music_audio_output.setVolume(1.0)

        self.video_widget = QVideoWidget(self)
        self.video_player.setVideoOutput(self.video_widget)

        self.clip_timer = QTimer(self)
        self.clip_timer.setInterval(40)
        self.clip_timer.timeout.connect(self._monitor_clip_end)

        self._build_ui()
        self._apply_theme()
        self._connect_signals()
        self._update_clip_summary()
        self._update_song_summary()
        self._update_track_details()
        self._update_action_availability()
        self.statusBar().setSizeGripEnabled(False)
        self.statusBar().showMessage("Load a video file and a folder of songs to begin.")

    def _build_ui(self) -> None:
        root = QWidget(self)
        root.setObjectName("RootShell")
        layout = QVBoxLayout(root)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetMinAndMaxSize)

        brand_row = QHBoxLayout()
        brand_row.setSpacing(12)

        logo = QSvgWidget(str(Path(__file__).parent / "static" / "logo-mark.svg"), self)
        logo.setObjectName("AppLogo")
        logo.setFixedSize(46, 46)

        brand_copy = QVBoxLayout()
        brand_copy.setSpacing(0)
        title = QLabel("audition", self)
        title.setObjectName("AppTitle")
        product_label = QLabel("MUSIC MATCHING FOR DAVINCI RESOLVE", self)
        product_label.setObjectName("AppProductLabel")
        brand_copy.addWidget(title)
        brand_copy.addWidget(product_label)

        brand_row.addWidget(logo, 0, Qt.AlignTop)
        brand_row.addLayout(brand_copy)
        brand_row.addStretch(1)

        subtitle = QLabel(
            "Load one local video, load a folder of songs, choose a clip and song offset, "
            "then cycle through tracks while replaying the same moment in sync.",
            self,
        )
        subtitle.setWordWrap(True)
        subtitle.setObjectName("AppSubtitle")

        layout.addLayout(brand_row)
        layout.addWidget(subtitle)

        splitter = QSplitter(Qt.Horizontal, self)
        splitter.setChildrenCollapsible(False)
        video_panel = self._build_video_panel()
        music_panel = self._build_music_panel()
        video_panel.setMinimumWidth(560)
        music_panel.setMinimumWidth(440)
        splitter.addWidget(video_panel)
        splitter.addWidget(music_panel)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([760, 620])

        layout.addWidget(splitter, 1)
        layout.addStretch(0)

        scroll_area = QScrollArea(self)
        scroll_area.setWidgetResizable(True)
        scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll_area.setWidget(root)
        self.setCentralWidget(scroll_area)

    def _build_video_panel(self) -> QWidget:
        panel = QGroupBox("Video", self)
        layout = QVBoxLayout(panel)
        layout.setSpacing(10)

        button_row = QGridLayout()
        button_row.setHorizontalSpacing(10)
        button_row.setVerticalSpacing(10)
        self.load_video_button = QPushButton("Load Video File", self)
        self.preview_video_button = QPushButton("Preview Video", self)
        self.load_video_button.setProperty("role", "secondary")
        self.preview_video_button.setProperty("role", "ghost")
        button_row.addWidget(self.load_video_button, 0, 0)
        button_row.addWidget(self.preview_video_button, 0, 1)

        self.video_file_label = QLabel("No video loaded", self)
        self.video_file_label.setWordWrap(True)
        self.video_file_label.setProperty("tone", "muted")

        self.video_widget.setMinimumHeight(360)
        self.video_widget.setObjectName("VideoStage")

        self.video_position_slider = QSlider(Qt.Horizontal, self)
        self.video_position_slider.setRange(0, 0)
        self.video_time_label = QLabel("0:00 / 0:00", self)
        self.video_time_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.video_time_label.setProperty("tone", "muted")

        slider_row = QHBoxLayout()
        slider_row.addWidget(self.video_position_slider, 1)
        slider_row.addWidget(self.video_time_label)

        clip_form = QFormLayout()
        clip_form.setHorizontalSpacing(14)
        clip_form.setVerticalSpacing(10)

        self.clip_start_spin = QDoubleSpinBox(self)
        self.clip_start_spin.setDecimals(1)
        self.clip_start_spin.setSingleStep(0.1)
        self.clip_start_spin.setRange(0.0, 0.0)
        self.clip_start_spin.setSuffix(" s")

        self.limit_clip_checkbox = QCheckBox("Stop clip at an end point", self)
        self.clip_end_spin = QDoubleSpinBox(self)
        self.clip_end_spin.setDecimals(1)
        self.clip_end_spin.setSingleStep(0.1)
        self.clip_end_spin.setRange(0.0, 0.0)
        self.clip_end_spin.setSuffix(" s")
        self.clip_end_spin.setEnabled(False)

        clip_end_row = QHBoxLayout()
        clip_end_row.addWidget(self.limit_clip_checkbox)
        clip_end_row.addWidget(self.clip_end_spin)

        clip_form.addRow("Clip start", self.clip_start_spin)
        clip_form.addRow("Clip end", clip_end_row)

        clip_button_row = QGridLayout()
        clip_button_row.setHorizontalSpacing(10)
        clip_button_row.setVerticalSpacing(10)
        self.set_clip_start_button = QPushButton("Use Current Position for Start", self)
        self.set_clip_end_button = QPushButton("Use Current Position for End", self)
        self.set_clip_start_button.setProperty("role", "ghost")
        self.set_clip_end_button.setProperty("role", "ghost")
        clip_button_row.addWidget(self.set_clip_start_button, 0, 0)
        clip_button_row.addWidget(self.set_clip_end_button, 0, 1)

        self.mute_video_checkbox = QCheckBox(
            "Mute original video audio during sync playback",
            self,
        )
        self.mute_video_checkbox.setChecked(True)

        self.clip_summary_label = QLabel(self)
        self.clip_summary_label.setWordWrap(True)
        self.clip_summary_label.setProperty("tone", "muted")

        layout.addLayout(button_row)
        layout.addWidget(self.video_file_label)
        layout.addWidget(self.video_widget, 1)
        layout.addLayout(slider_row)
        layout.addLayout(clip_form)
        layout.addLayout(clip_button_row)
        layout.addWidget(self.mute_video_checkbox)
        layout.addWidget(self.clip_summary_label)
        return panel

    def _build_music_panel(self) -> QWidget:
        panel = QGroupBox("Music", self)
        layout = QVBoxLayout(panel)
        layout.setSpacing(10)

        button_row = QGridLayout()
        button_row.setHorizontalSpacing(10)
        button_row.setVerticalSpacing(10)
        self.load_music_button = QPushButton("Load Music Folder", self)
        self.preview_song_button = QPushButton("Preview Song", self)
        self.play_button = QPushButton("Play", self)
        self.sync_button = QPushButton("Sync", self)
        self.load_music_button.setProperty("role", "secondary")
        self.preview_song_button.setProperty("role", "ghost")
        self.play_button.setProperty("role", "primary")
        self.sync_button.setProperty("role", "primary")
        button_row.addWidget(self.load_music_button, 0, 0)
        button_row.addWidget(self.preview_song_button, 0, 1)

        self.music_folder_label = QLabel("No music folder loaded", self)
        self.music_folder_label.setWordWrap(True)
        self.music_folder_label.setProperty("tone", "muted")

        filter_row = QGridLayout()
        filter_row.setHorizontalSpacing(10)
        filter_row.setVerticalSpacing(8)
        genre_label = QLabel("Genre Filter", self)
        self.genre_filter_combo = QComboBox(self)
        self.genre_filter_combo.addItem(ALL_GENRES_LABEL)
        pass_label = QLabel("Pass View", self)
        self.playlist_scope_combo = QComboBox(self)
        self.playlist_scope_combo.addItems([ALL_TRACKS_VIEW_LABEL, POSSIBILITIES_VIEW_LABEL])
        filter_row.addWidget(genre_label, 0, 0)
        filter_row.addWidget(self.genre_filter_combo, 0, 1)
        filter_row.addWidget(pass_label, 0, 2)
        filter_row.addWidget(self.playlist_scope_combo, 0, 3)

        self.current_song_name_label = QLabel("No song selected", self)
        self.current_song_name_label.setObjectName("NowPlayingTitle")
        self.current_song_path_label = QLabel("Choose a folder to build the playlist.", self)
        self.current_song_path_label.setWordWrap(True)
        self.current_song_path_label.setProperty("tone", "muted")

        possibility_row = QHBoxLayout()
        possibility_row.setSpacing(10)
        self.possibility_checkbox = QCheckBox("Keep this song for the second pass", self)
        self.clear_possibilities_button = QPushButton("Clear Possibilities", self)
        self.clear_possibilities_button.setProperty("role", "ghost")
        possibility_row.addWidget(self.possibility_checkbox)
        possibility_row.addStretch(1)
        possibility_row.addWidget(self.clear_possibilities_button)

        self.possibility_summary_label = QLabel("0 possibilities selected.", self)
        self.possibility_summary_label.setWordWrap(True)
        self.possibility_summary_label.setProperty("tone", "muted")

        self.song_offset_spin = QDoubleSpinBox(self)
        self.song_offset_spin.setDecimals(1)
        self.song_offset_spin.setSingleStep(0.1)
        self.song_offset_spin.setRange(0.0, 0.0)
        self.song_offset_spin.setSuffix(" s")
        self.song_offset_spin.hide()
        self.set_song_start_button = QPushButton("Set Start Point Here", self)
        self.set_song_start_button.setProperty("role", "secondary")
        primary_button_width = max(
            self.play_button.sizeHint().width(),
            self.sync_button.sizeHint().width(),
        )
        self.play_button.setMinimumWidth(primary_button_width)
        self.sync_button.setMinimumWidth(primary_button_width)
        self.set_song_start_button.setMinimumWidth(max(
            self.set_song_start_button.sizeHint().width(),
            primary_button_width,
        ))

        self.song_playhead_slider = QSlider(Qt.Horizontal, self)
        self.song_playhead_slider.setRange(0, 0)
        self.song_playhead_label = QLabel("Playhead", self)
        self.song_playhead_label.setProperty("tone", "muted")
        self.song_playhead_time_label = QLabel("0:00 / 0:00", self)
        self.song_playhead_time_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.song_playhead_time_label.setProperty("tone", "muted")

        self.song_waveform_widget = SongWaveformWidget(self)
        self.song_waveform_widget.setObjectName("SongWaveform")

        playhead_column = QVBoxLayout()
        playhead_column.setSpacing(6)
        playhead_header = QHBoxLayout()
        playhead_header.addWidget(self.song_playhead_label)
        playhead_header.addStretch(1)
        playhead_header.addWidget(self.song_playhead_time_label)
        playhead_column.addLayout(playhead_header)
        playhead_column.addWidget(self.song_waveform_widget)
        playhead_column.addWidget(self.song_playhead_slider)

        action_row = QHBoxLayout()
        action_row.setSpacing(10)
        action_row.addWidget(self.play_button, 1)
        action_row.addWidget(self.set_song_start_button, 1)
        action_row.addWidget(self.sync_button, 1)

        self.song_summary_label = QLabel(self)
        self.song_summary_label.setWordWrap(True)
        self.song_summary_label.setProperty("tone", "muted")

        song_nav_row = QHBoxLayout()
        self.previous_song_button = QPushButton("Previous Song", self)
        self.next_song_button = QPushButton("Next Song", self)
        self.previous_song_button.setProperty("role", "secondary")
        self.next_song_button.setProperty("role", "secondary")
        song_nav_row.addWidget(self.previous_song_button)
        song_nav_row.addWidget(self.next_song_button)

        self.playlist_widget = QListWidget(self)
        self.playlist_widget.setObjectName("TrackPlaylist")

        layout.addLayout(button_row)
        layout.addWidget(self.music_folder_label)
        layout.addLayout(filter_row)
        layout.addWidget(self.current_song_name_label)
        layout.addWidget(self.current_song_path_label)
        layout.addLayout(possibility_row)
        layout.addWidget(self.possibility_summary_label)
        layout.addLayout(action_row)
        layout.addLayout(playhead_column)
        layout.addWidget(self.song_summary_label)
        layout.addLayout(song_nav_row)
        layout.addWidget(self.playlist_widget, 1)
        return panel

    def _apply_theme(self) -> None:
        self.setStyleSheet(
            """
            QMainWindow {
                background: #07090d;
            }
            QWidget#RootShell {
                background: qlineargradient(
                    x1: 0, y1: 0, x2: 1, y2: 1,
                    stop: 0 #0b0e14,
                    stop: 0.45 #111621,
                    stop: 1 #090c11
                );
            }
            QLabel {
                color: #e8edf7;
                font-size: 13px;
            }
            QLabel#AppTitle {
                color: #f6f2ea;
                font-family: "Segoe UI";
                font-size: 32px;
                font-weight: 700;
                letter-spacing: -1px;
            }
            QLabel#AppProductLabel {
                color: #e88951;
                font-family: "Segoe UI";
                font-size: 10px;
                font-weight: 700;
                letter-spacing: 2px;
            }
            QLabel#AppSubtitle {
                color: #98a4ba;
                font-size: 12px;
                line-height: 1.45;
            }
            QLabel#NowPlayingTitle {
                color: #faf6ee;
                font-size: 18px;
                font-weight: 700;
            }
            QLabel[tone="muted"] {
                color: #8d9ab0;
            }
            QGroupBox {
                color: #f3efe8;
                font-size: 14px;
                font-weight: 700;
                border: 1px solid #1f2a3b;
                border-radius: 18px;
                margin-top: 12px;
                padding: 14px 14px 12px 14px;
                background: rgba(18, 23, 33, 0.92);
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 14px;
                padding: 0 8px;
                color: #f3efe8;
                background: #121721;
            }
            QPushButton {
                min-height: 34px;
                padding: 6px 14px;
                border-radius: 12px;
                border: 1px solid #263244;
                background: #161d29;
                color: #edf1f7;
                font-size: 13px;
                font-weight: 600;
            }
            QPushButton:hover {
                border-color: #3a4d6a;
                background: #1a2331;
            }
            QPushButton:pressed {
                background: #111822;
            }
            QPushButton[role="primary"] {
                background: qlineargradient(
                    x1: 0, y1: 0, x2: 1, y2: 0,
                    stop: 0 #d4af6a,
                    stop: 1 #b88846
                );
                color: #16110b;
                border-color: #e2c38a;
            }
            QPushButton[role="primary"]:hover {
                background: qlineargradient(
                    x1: 0, y1: 0, x2: 1, y2: 0,
                    stop: 0 #e2bf7a,
                    stop: 1 #c7954c
                );
                border-color: #f0d39f;
            }
            QPushButton[role="secondary"] {
                background: #17202d;
                color: #f0f4fb;
            }
            QPushButton[role="ghost"] {
                background: rgba(0, 0, 0, 0);
                border-color: #29384d;
                color: #c9d3e4;
            }
            QPushButton:disabled {
                background: #111722;
                border-color: #1a2331;
                color: #4c5970;
            }
            QListWidget#TrackPlaylist,
            QComboBox,
            QDoubleSpinBox {
                background: #0f141d;
                color: #eef2f8;
                border: 1px solid #253144;
                border-radius: 12px;
                padding: 7px 10px;
                selection-background-color: #1f314a;
                selection-color: #ffffff;
            }
            QListWidget#TrackPlaylist::item {
                border-radius: 10px;
                padding: 8px 10px;
                margin: 3px 0;
            }
            QListWidget#TrackPlaylist::item:hover {
                background: #152031;
            }
            QListWidget#TrackPlaylist::item:selected {
                background: qlineargradient(
                    x1: 0, y1: 0, x2: 1, y2: 0,
                    stop: 0 #203552,
                    stop: 1 #1a2638
                );
                border: 1px solid #35517a;
            }
            QComboBox::drop-down {
                width: 26px;
                border: none;
            }
            QComboBox::down-arrow {
                image: none;
                width: 0px;
                height: 0px;
            }
            QAbstractItemView {
                background: #0f141d;
                color: #eef2f8;
                border: 1px solid #253144;
                selection-background-color: #203552;
            }
            QCheckBox {
                color: #d9e1ef;
                spacing: 8px;
            }
            QCheckBox::indicator {
                width: 16px;
                height: 16px;
                border-radius: 5px;
                border: 1px solid #38506f;
                background: #0d1219;
            }
            QCheckBox::indicator:checked {
                background: #d4af6a;
                border-color: #e7c98f;
            }
            QSlider::groove:horizontal {
                height: 6px;
                border-radius: 3px;
                background: #1c2533;
            }
            QSlider::sub-page:horizontal {
                border-radius: 3px;
                background: qlineargradient(
                    x1: 0, y1: 0, x2: 1, y2: 0,
                    stop: 0 #5a7bd8,
                    stop: 1 #88a7ff
                );
            }
            QSlider::handle:horizontal {
                width: 16px;
                margin: -6px 0;
                border-radius: 8px;
                border: 1px solid #d8c08d;
                background: #f4efe4;
            }
            QSlider::handle:horizontal:hover {
                background: #fff7e8;
            }
            QStatusBar {
                background: rgba(9, 12, 18, 0.95);
                color: #93a1b7;
                border-top: 1px solid #1b2534;
            }
            QStatusBar::item {
                border: none;
            }
            QSplitter::handle {
                background: #101622;
                width: 8px;
            }
            QSplitter::handle:hover {
                background: #1e2940;
            }
            QVideoWidget#VideoStage {
                background: #07090d;
                border: 1px solid #253144;
                border-radius: 18px;
            }
            """
        )

    def _connect_signals(self) -> None:
        self.load_video_button.clicked.connect(self._choose_video_file)
        self.preview_video_button.clicked.connect(self._request_video_preview)
        self.set_clip_start_button.clicked.connect(self._set_clip_start_from_current_position)
        self.set_clip_end_button.clicked.connect(self._set_clip_end_from_current_position)

        self.load_music_button.clicked.connect(self._choose_music_folder)
        self.preview_song_button.clicked.connect(self._request_song_preview)
        self.sync_button.clicked.connect(self._request_sync_start)
        self.set_song_start_button.clicked.connect(self._set_song_start_from_playhead)
        self.previous_song_button.clicked.connect(lambda: self._cycle_track(-1))
        self.next_song_button.clicked.connect(lambda: self._cycle_track(1))
        self.play_button.clicked.connect(self._toggle_playback_button)

        self.limit_clip_checkbox.toggled.connect(self._on_limit_clip_toggled)
        self.clip_start_spin.valueChanged.connect(self._update_clip_summary)
        self.clip_end_spin.valueChanged.connect(self._update_clip_summary)

        self.song_offset_spin.valueChanged.connect(self._on_song_offset_spin_changed)
        self.song_playhead_slider.sliderPressed.connect(self._on_song_playhead_pressed)
        self.song_playhead_slider.sliderReleased.connect(self._on_song_playhead_released)
        self.song_playhead_slider.valueChanged.connect(self._on_song_playhead_value_changed)
        self.genre_filter_combo.currentTextChanged.connect(self._on_genre_filter_changed)
        self.playlist_scope_combo.currentTextChanged.connect(self._on_playlist_scope_changed)
        self.possibility_checkbox.toggled.connect(self._on_possibility_toggled)
        self.clear_possibilities_button.clicked.connect(self._clear_possibilities)
        self.playlist_widget.currentRowChanged.connect(self._on_playlist_row_changed)

        self.video_position_slider.sliderPressed.connect(self._on_video_slider_pressed)
        self.video_position_slider.sliderReleased.connect(self._on_video_slider_released)
        self.video_position_slider.valueChanged.connect(self._on_video_slider_value_changed)

        self.video_player.durationChanged.connect(self._on_video_duration_changed)
        self.video_player.positionChanged.connect(self._on_video_position_changed)
        self.video_player.mediaStatusChanged.connect(self._on_video_media_status_changed)
        self.video_player.errorOccurred.connect(self._on_video_error)

        self.music_player.durationChanged.connect(self._on_song_duration_changed)
        self.music_player.positionChanged.connect(self._on_song_position_changed)
        self.music_player.mediaStatusChanged.connect(self._on_song_media_status_changed)
        self.music_player.errorOccurred.connect(self._on_song_error)

        self.space_shortcut = QShortcut(QKeySequence("Space"), self)
        self.space_shortcut.setContext(Qt.ApplicationShortcut)
        self.space_shortcut.activated.connect(self._toggle_space_shortcut)

        self.previous_track_shortcut = QShortcut(QKeySequence("Left"), self)
        self.previous_track_shortcut.setContext(Qt.ApplicationShortcut)
        self.previous_track_shortcut.activated.connect(lambda: self._cycle_track(-1))

        self.next_track_shortcut = QShortcut(QKeySequence("Right"), self)
        self.next_track_shortcut.setContext(Qt.ApplicationShortcut)
        self.next_track_shortcut.activated.connect(lambda: self._cycle_track(1))

    def _choose_video_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Choose Video File",
            str(Path.home()),
            VIDEO_FILTER,
        )
        if not path:
            return

        self._pause_all(update_status=False)
        self.pending_action = None
        self.video_ready = False
        self.video_path = Path(path)
        self.video_file_label.setText(str(self.video_path))
        self.video_position_slider.setRange(0, 0)
        self.video_time_label.setText("0:00 / 0:00")
        self.video_player.setSource(QUrl.fromLocalFile(path))
        self._update_action_availability()
        self._update_clip_summary()
        self.statusBar().showMessage(f"Loaded video file {self.video_path.name}.")

    def _choose_music_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self,
            "Choose Music Folder",
            str(Path.home()),
        )
        if not folder:
            return

        base_path = Path(folder)
        tracks = self._discover_tracks(base_path)
        self._pause_all(update_status=False)
        self.pending_action = None
        self.all_tracks = tracks
        self._track_lookup = {track.path: track for track in tracks}
        self.tracks = []
        self.possible_track_paths.clear()
        self.song_offset_by_path_ms.clear()
        self._waveform_cache.clear()
        self._waveform_retry_counts.clear()
        self._waveform_preload_queue = []
        self._cancel_waveform_decode(foreground=True)
        self._cancel_waveform_decode(foreground=False)
        self.current_track_index = -1
        self.audio_ready = False
        self._pending_song_offset_ms = 0
        self._requested_song_preview_position_ms = None
        self._populate_genre_filter_options()
        with QSignalBlocker(self.playlist_scope_combo):
            self.playlist_scope_combo.setCurrentText(ALL_TRACKS_VIEW_LABEL)
        self._update_possibility_controls()

        if not tracks:
            self.music_folder_label.setText(f"{base_path} (no supported audio files found)")
            self.current_song_name_label.setText("No song selected")
            self.current_song_path_label.setText("No supported audio files were found in that folder.")
            self.song_playhead_slider.setRange(0, 0)
            self.song_offset_spin.setRange(0.0, 0.0)
            self._set_song_offset_ms(0)
            self._update_song_playhead_display(0, 0)
            self.song_waveform_widget.clear_waveform("No supported audio files were found in that folder.")
            with QSignalBlocker(self.playlist_widget):
                self.playlist_widget.clear()
            self._update_action_availability()
            self.statusBar().showMessage("No supported audio files were found in that folder.")
            return

        self.music_folder_label.setText(f"{base_path} ({len(tracks)} songs)")
        self._apply_track_filters()
        self._update_action_availability()
        self.statusBar().showMessage(f"Loaded {len(tracks)} songs from {base_path.name}.")

    def _discover_tracks(self, folder: Path) -> list[Track]:
        results: list[Track] = []
        for path in sorted(folder.rglob("*")):
            if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS:
                results.append(
                    Track(
                        path=path,
                        relative_label=str(path.relative_to(folder)),
                        genres=self._read_track_genres(path),
                    )
                )
        return results

    def _read_track_genres(self, path: Path) -> tuple[str, ...]:
        raw_genres: list[str] = []

        if MutagenFile is not None:
            for easy in (True, False):
                try:
                    metadata = MutagenFile(path, easy=easy)
                except Exception:
                    metadata = None
                raw_genres.extend(self._extract_genre_values(metadata))

        if not raw_genres and TinyTag is not None:
            try:
                tiny_tag = TinyTag.get(str(path))
            except Exception:
                tiny_tag = None
            if tiny_tag is not None and tiny_tag.genre:
                raw_genres.append(str(tiny_tag.genre))

        cleaned_genres: list[str] = []
        seen: set[str] = set()

        for raw_genre in raw_genres:
            for genre in GENRE_SPLIT_PATTERN.split(raw_genre):
                normalized = genre.strip()
                if not normalized:
                    continue
                normalized_key = normalized.casefold()
                if normalized_key not in seen:
                    seen.add(normalized_key)
                    cleaned_genres.append(normalized)

        return tuple(cleaned_genres) or (UNKNOWN_GENRE_LABEL,)

    def _request_waveform_for_track(self, track: Track) -> None:
        cached_peaks = self._waveform_cache.get(track.path)
        if cached_peaks is not None:
            if cached_peaks:
                self.song_waveform_widget.set_waveform(cached_peaks)
            else:
                self.song_waveform_widget.clear_waveform("Waveform unavailable for this song.")
            self.song_waveform_widget.set_positions(
                self.music_player.position(),
                self.music_player.duration(),
                self._pending_song_offset_ms,
            )
            self._refresh_waveform_preload_queue()
            return

        self.song_waveform_widget.clear_waveform(f"Loading waveform for {track.path.name}...")
        self.song_waveform_widget.set_positions(0, 0, self._pending_song_offset_ms)
        self._start_waveform_decode(track, foreground=True)
        self._refresh_waveform_preload_queue()

    def _on_waveform_buffer_ready(self, decoder: QAudioDecoder, foreground: bool) -> None:
        active_decoder = (
            self._foreground_waveform_decoder if foreground else self._preload_waveform_decoder
        )
        active_job = self._foreground_waveform_job if foreground else self._preload_waveform_job
        if active_decoder is not decoder or active_job is None:
            return

        while decoder.bufferAvailable():
            self._consume_waveform_buffer(decoder.read(), active_job)

    def _consume_waveform_buffer(self, audio_buffer, job: WaveformDecodeJob) -> None:
        if audio_buffer.byteCount() <= 0:
            return

        audio_format = audio_buffer.format()
        channel_count = max(1, audio_format.channelCount())
        bytes_per_sample = max(1, audio_format.bytesPerSample())
        frame_bytes = channel_count * bytes_per_sample
        raw_data = bytes(audio_buffer.constData())
        usable_length = len(raw_data) - (len(raw_data) % frame_bytes)
        if usable_length <= 0:
            return

        sample_format = audio_format.sampleFormat()
        stride_frames = self._waveform_frame_stride(audio_format)
        sample_iter = self._iter_normalized_frame_amplitudes(
            raw_data[:usable_length],
            channel_count,
            sample_format,
            stride_frames,
        )
        for amplitude in sample_iter:
            job.chunk_peak = max(job.chunk_peak, amplitude)
            job.chunk_energy_sum += amplitude * amplitude
            job.chunk_frame_count += 1
            if job.chunk_frame_count >= WAVEFORM_CHUNK_FRAME_COUNT:
                self._flush_waveform_chunk(job)

    def _iter_normalized_frame_amplitudes(
        self,
        raw_data: bytes,
        channel_count: int,
        sample_format: QAudioFormat.SampleFormat,
        stride_frames: int,
    ):
        if sample_format == QAudioFormat.SampleFormat.UInt8:
            frame_struct = struct.Struct("<" + ("B" * channel_count))
            step_bytes = frame_struct.size * max(1, stride_frames)
            for offset in range(0, len(raw_data) - frame_struct.size + 1, step_bytes):
                frame = frame_struct.unpack_from(raw_data, offset)
                yield max(abs((sample - 128) / 128) for sample in frame)
        elif sample_format == QAudioFormat.SampleFormat.Int16:
            frame_struct = struct.Struct("<" + ("h" * channel_count))
            step_bytes = frame_struct.size * max(1, stride_frames)
            for offset in range(0, len(raw_data) - frame_struct.size + 1, step_bytes):
                frame = frame_struct.unpack_from(raw_data, offset)
                yield max(abs(sample / 32768) for sample in frame)
        elif sample_format == QAudioFormat.SampleFormat.Int32:
            frame_struct = struct.Struct("<" + ("i" * channel_count))
            step_bytes = frame_struct.size * max(1, stride_frames)
            for offset in range(0, len(raw_data) - frame_struct.size + 1, step_bytes):
                frame = frame_struct.unpack_from(raw_data, offset)
                yield max(abs(sample / 2147483648) for sample in frame)
        elif sample_format == QAudioFormat.SampleFormat.Float:
            frame_struct = struct.Struct("<" + ("f" * channel_count))
            step_bytes = frame_struct.size * max(1, stride_frames)
            for offset in range(0, len(raw_data) - frame_struct.size + 1, step_bytes):
                frame = frame_struct.unpack_from(raw_data, offset)
                yield max(min(abs(sample), 1.0) for sample in frame)

    def _on_waveform_decode_finished(self, decoder: QAudioDecoder, foreground: bool) -> None:
        active_decoder = (
            self._foreground_waveform_decoder if foreground else self._preload_waveform_decoder
        )
        job = self._foreground_waveform_job if foreground else self._preload_waveform_job
        if active_decoder is not decoder or job is None:
            return

        retry_track: Track | None = None
        self._flush_waveform_chunk(job)

        peaks = job.peaks[:]
        track_path = job.track.path
        if peaks:
            self._waveform_cache[track_path] = peaks
            self._waveform_retry_counts.pop(track_path, None)
            current_track = self._current_track()
            if foreground and current_track is not None and current_track.path == track_path:
                self.song_waveform_widget.set_waveform(peaks)
                self.song_waveform_widget.set_positions(
                    self.music_player.position(),
                    self.music_player.duration(),
                    self._song_offset_ms(),
                )
        elif foreground:
            retry_count = self._waveform_retry_counts.get(track_path, 0)
            if retry_count < 1:
                self._waveform_retry_counts[track_path] = retry_count + 1
                retry_track = job.track
            else:
                current_track = self._current_track()
                if current_track is not None and current_track.path == track_path:
                    self.song_waveform_widget.clear_waveform("Waveform unavailable for this song.")
                    self.song_waveform_widget.set_positions(
                        self.music_player.position(),
                        self.music_player.duration(),
                        self._song_offset_ms(),
                    )

        self._set_waveform_decode_slot(foreground, None, None)
        decoder.deleteLater()
        if retry_track is not None:
            self._start_waveform_decode(retry_track, foreground=True)
        else:
            self._start_next_waveform_preload()

    def _waveform_frame_stride(self, audio_format: QAudioFormat) -> int:
        sample_rate = max(1, audio_format.sampleRate())
        return max(1, sample_rate // WAVEFORM_SAMPLES_PER_SECOND)

    def _flush_waveform_chunk(self, job: WaveformDecodeJob) -> None:
        if job.chunk_frame_count <= 0:
            return
        rms = math.sqrt(job.chunk_energy_sum / job.chunk_frame_count)
        envelope = min(1.0, max(rms * 1.35, job.chunk_peak * 0.58))
        job.peaks.append(envelope)
        job.chunk_peak = 0.0
        job.chunk_energy_sum = 0.0
        job.chunk_frame_count = 0

    def _set_waveform_decode_slot(
        self,
        foreground: bool,
        decoder: QAudioDecoder | None,
        job: WaveformDecodeJob | None,
    ) -> None:
        if foreground:
            self._foreground_waveform_decoder = decoder
            self._foreground_waveform_job = job
        else:
            self._preload_waveform_decoder = decoder
            self._preload_waveform_job = job

    def _cancel_waveform_decode(self, foreground: bool) -> None:
        decoder = self._foreground_waveform_decoder if foreground else self._preload_waveform_decoder
        if decoder is None:
            return
        self._set_waveform_decode_slot(foreground, None, None)
        decoder.stop()
        decoder.deleteLater()

    def _start_waveform_decode(self, track: Track, foreground: bool) -> None:
        active_job = self._foreground_waveform_job if foreground else self._preload_waveform_job
        if active_job is not None and active_job.track.path == track.path:
            return

        if foreground and self._preload_waveform_job is not None:
            if self._preload_waveform_job.track.path == track.path:
                self._cancel_waveform_decode(foreground=False)

        if foreground:
            self._cancel_waveform_decode(foreground=True)
        elif self._preload_waveform_decoder is not None:
            return

        decoder = QAudioDecoder(self)
        job = WaveformDecodeJob(track=track, foreground=foreground, peaks=[])
        decoder.bufferReady.connect(
            lambda current_decoder=decoder, current_foreground=foreground: (
                self._on_waveform_buffer_ready(current_decoder, current_foreground)
            )
        )
        decoder.finished.connect(
            lambda current_decoder=decoder, current_foreground=foreground: (
                self._on_waveform_decode_finished(current_decoder, current_foreground)
            )
        )
        self._set_waveform_decode_slot(foreground, decoder, job)
        decoder.setSource(QUrl.fromLocalFile(str(track.path)))
        decoder.start()

    def _refresh_waveform_preload_queue(self) -> None:
        if not self.tracks or self.current_track_index < 0:
            self._waveform_preload_queue = []
            return

        candidate_paths: list[Path] = []
        for distance in range(1, WAVEFORM_PRELOAD_RADIUS + 1):
            for direction in (1, -1):
                index = self.current_track_index + (distance * direction)
                if 0 <= index < len(self.tracks):
                    candidate_paths.append(self.tracks[index].path)

        active_paths = {
            job.track.path
            for job in (self._foreground_waveform_job, self._preload_waveform_job)
            if job is not None
        }
        deduped_paths: list[Path] = []
        seen: set[Path] = set()
        for path in candidate_paths:
            if path in seen or path in self._waveform_cache or path in active_paths:
                continue
            seen.add(path)
            deduped_paths.append(path)

        self._waveform_preload_queue = deduped_paths
        self._start_next_waveform_preload()

    def _start_next_waveform_preload(self) -> None:
        if self._preload_waveform_decoder is not None:
            return

        while self._waveform_preload_queue:
            next_path = self._waveform_preload_queue.pop(0)
            if next_path in self._waveform_cache:
                continue
            if self._foreground_waveform_job is not None and self._foreground_waveform_job.track.path == next_path:
                continue
            track = self._track_lookup.get(next_path)
            if track is None:
                continue
            self._start_waveform_decode(track, foreground=False)
            return

    def _extract_genre_values(self, metadata: object) -> list[str]:
        tags = getattr(metadata, "tags", None)
        if tags is None:
            return []

        raw_values: list[str] = []
        if hasattr(tags, "get"):
            raw_values.extend(self._flatten_metadata_values(tags.get("genre", [])))

        if hasattr(tags, "items"):
            for key, value in tags.items():
                key_text = str(key).casefold()
                if key_text in KNOWN_GENRE_TAG_NAMES or "genre" in key_text:
                    raw_values.extend(self._flatten_metadata_values(value))

        return raw_values

    def _flatten_metadata_values(self, value: object) -> list[str]:
        if value is None:
            return []

        if isinstance(value, bytes):
            return [self._decode_metadata_bytes(value)]

        if isinstance(value, str):
            return [value]

        text_value = getattr(value, "text", None)
        if text_value is not None:
            return self._flatten_metadata_values(text_value)

        direct_value = getattr(value, "value", None)
        if direct_value is not None:
            return self._flatten_metadata_values(direct_value)

        if isinstance(value, (list, tuple, set)):
            flattened: list[str] = []
            for item in value:
                flattened.extend(self._flatten_metadata_values(item))
            return flattened

        return [str(value)]

    def _decode_metadata_bytes(self, value: bytes) -> str:
        for encoding in ("utf-8", "utf-16", "latin-1"):
            try:
                return value.decode(encoding).strip("\x00").strip()
            except UnicodeDecodeError:
                continue
        return value.decode("utf-8", errors="ignore").strip("\x00").strip()

    def _populate_genre_filter_options(self) -> None:
        current_selection = self.genre_filter_combo.currentText() or ALL_GENRES_LABEL
        genre_names = sorted(
            {genre for track in self.all_tracks for genre in track.genres},
            key=str.casefold,
        )
        options = [ALL_GENRES_LABEL, *genre_names]

        with QSignalBlocker(self.genre_filter_combo):
            self.genre_filter_combo.clear()
            self.genre_filter_combo.addItems(options)
            target_selection = current_selection if current_selection in options else ALL_GENRES_LABEL
            self.genre_filter_combo.setCurrentText(target_selection)

    def _apply_track_filters(self) -> None:
        selected_genre = self.genre_filter_combo.currentText() or ALL_GENRES_LABEL
        scope = self.playlist_scope_combo.currentText() or ALL_TRACKS_VIEW_LABEL
        current_track = self._current_track()
        current_track_path = current_track.path if current_track else None
        restart_sync = self._is_sync_restart_requested()
        filtered_tracks = [
            track
            for track in self.all_tracks
            if (selected_genre == ALL_GENRES_LABEL or selected_genre in track.genres)
            and (scope == ALL_TRACKS_VIEW_LABEL or track.path in self.possible_track_paths)
        ]

        self.tracks = filtered_tracks

        with QSignalBlocker(self.playlist_widget):
            self.playlist_widget.clear()
            for track in filtered_tracks:
                label = track.path.name
                if track.path in self.possible_track_paths:
                    label = f"[possible] {label}"
                item = QListWidgetItem(label)
                item.setToolTip(f"{track.relative_label}\nGenre: {track.genre_label}")
                self.playlist_widget.addItem(item)

        if not filtered_tracks:
            self._pause_all(update_status=False)
            self.current_track_index = -1
            self.audio_ready = False
            self._waveform_preload_queue = []
            self._waveform_retry_counts.clear()
            self._cancel_waveform_decode(foreground=True)
            self._cancel_waveform_decode(foreground=False)
            self.music_player.setSource(QUrl())
            self.current_song_name_label.setText("No song selected")
            self.current_song_path_label.setText(
                f"No songs match the current filters: {self._current_filter_summary()}."
            )
            self.song_playhead_slider.setRange(0, 0)
            self.song_offset_spin.setRange(0.0, 0.0)
            self._set_song_offset_ms(0)
            self._update_song_playhead_display(0, 0)
            self.song_waveform_widget.clear_waveform("No songs match the current filters.")
            self._update_possibility_controls()
            self._update_action_availability()
            self.statusBar().showMessage(
                f"No songs match the current filters: {self._current_filter_summary()}."
            )
            return

        target_index = 0
        if current_track_path is not None:
            for index, track in enumerate(filtered_tracks):
                if track.path == current_track_path:
                    target_index = index
                    break

        with QSignalBlocker(self.playlist_widget):
            self.playlist_widget.setCurrentRow(target_index)

        selected_track = filtered_tracks[target_index]
        self.current_track_index = target_index
        self._update_track_details()
        self._update_possibility_controls()
        self._update_action_availability()

        if current_track_path == selected_track.path:
            self._refresh_waveform_preload_queue()
            self.statusBar().showMessage(
                f"Showing {len(filtered_tracks)} song(s) for {self._current_filter_summary()}."
            )
            return

        self._load_selected_track(target_index, restart_sync=restart_sync)
        if restart_sync:
            self.statusBar().showMessage(
                f"Switched to {selected_track.path.name} and restarting sync playback."
            )
        else:
            self.statusBar().showMessage(
                f"Showing {len(filtered_tracks)} song(s) for {self._current_filter_summary()}. "
                f"Selected {selected_track.path.name}."
            )

    def _on_genre_filter_changed(self, _genre: str) -> None:
        self._apply_track_filters()

    def _on_playlist_scope_changed(self, _scope: str) -> None:
        self._apply_track_filters()

    def _on_possibility_toggled(self, checked: bool) -> None:
        track = self._current_track()
        if track is None:
            return

        if checked:
            self.possible_track_paths.add(track.path)
            self.statusBar().showMessage(f"Marked {track.path.name} as a possibility.")
        else:
            self.possible_track_paths.discard(track.path)
            self.statusBar().showMessage(f"Removed {track.path.name} from possibilities.")

        self._update_possibility_controls()
        self._apply_track_filters()

    def _clear_possibilities(self) -> None:
        if not self.possible_track_paths:
            self.statusBar().showMessage("There are no saved possibilities to clear.")
            return

        self.possible_track_paths.clear()
        self._update_possibility_controls()
        self._apply_track_filters()
        self.statusBar().showMessage("Cleared all saved possibilities.")

    def _current_filter_summary(self) -> str:
        selected_genre = self.genre_filter_combo.currentText() or ALL_GENRES_LABEL
        scope = self.playlist_scope_combo.currentText() or ALL_TRACKS_VIEW_LABEL
        return f"{selected_genre} / {scope}"

    def _on_playlist_row_changed(self, row: int) -> None:
        if row < 0 or row >= len(self.tracks):
            return

        restart_sync = self._is_sync_restart_requested()
        self._load_selected_track(row, restart_sync=restart_sync)
        track = self.tracks[row]

        if restart_sync:
            self.statusBar().showMessage(f"Loading {track.path.name} and restarting sync playback.")
        else:
            self.statusBar().showMessage(f"Selected {track.path.name}.")

    def _cycle_track(self, step: int) -> None:
        if not self.tracks:
            self.statusBar().showMessage("Load a music folder first.")
            return

        next_index = (self.current_track_index + step) % len(self.tracks)
        self.playlist_widget.setCurrentRow(next_index)

    def _request_video_preview(self) -> None:
        if not self.video_path:
            self.statusBar().showMessage("Choose a video file first.")
            return
        self.pending_action = "video_preview"
        self._run_pending_action_if_ready()
        if self.pending_action:
            self.statusBar().showMessage("Loading video preview.")

    def _request_song_preview(self) -> None:
        if self.current_track_index < 0:
            self.statusBar().showMessage("Choose a song first.")
            return
        self._requested_song_preview_position_ms = None
        self.pending_action = "song_preview"
        self._run_pending_action_if_ready()
        if self.pending_action:
            self.statusBar().showMessage("Loading song preview.")

    def _request_resume_playback(self) -> None:
        if not self.video_path:
            self.statusBar().showMessage("Choose a video file first.")
            return
        if self.current_track_index < 0:
            self.statusBar().showMessage("Choose a song first.")
            return

        clip_start = self._clip_start_ms()
        clip_end = self._clip_end_ms()
        if clip_end is not None and clip_end <= clip_start:
            self.statusBar().showMessage("Clip end must be greater than clip start.")
            return

        self._pending_resume_video_position_ms = self.video_player.position()
        self._pending_resume_song_position_ms = self.song_playhead_slider.value()
        self._requested_song_preview_position_ms = None
        self.pending_action = "resume"
        self._run_pending_action_if_ready()
        if self.pending_action:
            self.statusBar().showMessage("Loading media to resume playback.")

    def _request_sync_start(self) -> None:
        if not self.video_path:
            self.statusBar().showMessage("Choose a video file first.")
            return
        if self.current_track_index < 0:
            self.statusBar().showMessage("Choose a song first.")
            return

        clip_start = self._clip_start_ms()
        clip_end = self._clip_end_ms()
        if clip_end is not None and clip_end <= clip_start:
            self.statusBar().showMessage("Clip end must be greater than clip start.")
            return

        self._requested_song_preview_position_ms = None
        self.pending_action = "sync"
        self._run_pending_action_if_ready()
        if self.pending_action:
            self.statusBar().showMessage("Loading media for sync playback.")

    def _run_pending_action_if_ready(self) -> None:
        if self.pending_action == "video_preview" and self.video_ready:
            self.pending_action = None
            self._start_video_preview()
        elif self.pending_action == "song_preview" and self.audio_ready:
            self.pending_action = None
            self._start_song_preview()
        elif self.pending_action == "resume" and self.video_ready and self.audio_ready:
            self.pending_action = None
            self._start_resume_playback()
        elif self.pending_action == "sync" and self.video_ready and self.audio_ready:
            self._schedule_pending_sync_start()

    def _load_selected_track(self, row: int, restart_sync: bool) -> None:
        self._pause_all(update_status=False)
        self.pending_action = "sync" if restart_sync else None
        self.current_track_index = row
        self.audio_ready = False
        self._requested_song_preview_position_ms = None
        track = self.tracks[row]
        self._pending_song_offset_ms = self.song_offset_by_path_ms.get(track.path, 0)
        self._update_song_offset_controls_for_loading_track()
        self._update_song_playhead_display(0, 0)
        self.music_player.stop()
        self.music_player.setSource(QUrl.fromLocalFile(str(track.path)))
        self.audio_ready = self.music_player.mediaStatus() in READY_MEDIA_STATUSES
        self._request_waveform_for_track(track)
        self._update_track_details()
        self._update_possibility_controls()
        self._update_action_availability()
        QTimer.singleShot(0, self._run_pending_action_if_ready)

    def _is_sync_restart_requested(self) -> bool:
        return self.playback_mode == "sync" or self.pending_action == "sync"

    def _schedule_pending_sync_start(self) -> None:
        if self._pending_sync_start_scheduled:
            return
        self._pending_sync_start_scheduled = True
        QTimer.singleShot(SYNC_START_SETTLE_MS, self._finish_pending_sync_start)

    def _finish_pending_sync_start(self) -> None:
        self._pending_sync_start_scheduled = False
        if self.pending_action != "sync":
            return
        if not (self.video_ready and self.audio_ready):
            return
        self.pending_action = None
        self._start_sync_playback()

    def _start_video_preview(self) -> None:
        self._pause_all(update_status=False)
        if self.video_player.duration() > 0 and self.video_player.position() >= self.video_player.duration() - 100:
            self.video_player.setPosition(0)
        self.video_audio_output.setMuted(False)
        self.playback_mode = "video_preview"
        self.video_player.play()
        self._update_action_availability()
        self.statusBar().showMessage("Previewing video.")

    def _start_song_preview(self) -> None:
        self._pause_all(update_status=False)
        self.playback_mode = "song_preview"
        preview_position = self._requested_song_preview_position_ms
        if preview_position is None:
            preview_position = self._safe_song_offset_ms()
        preview_position = max(0, min(preview_position, max(self.music_player.duration(), 0)))
        self._requested_song_preview_position_ms = None
        self.music_player.setPosition(preview_position)
        self.music_player.play()
        self._update_action_availability()
        track = self._current_track()
        if track:
            self.statusBar().showMessage(
                f"Previewing {track.path.name} from {format_ms(preview_position)}."
            )

    def _start_resume_playback(self) -> None:
        self._pause_all(update_status=False)
        clip_end = self._clip_end_ms()
        track = self._current_track()
        if not track:
            self.statusBar().showMessage("Choose a song first.")
            return

        video_position = max(0, min(self._pending_resume_video_position_ms, max(self.video_player.duration(), 0)))
        song_position = max(0, min(self._pending_resume_song_position_ms, max(self.music_player.duration(), 0)))
        self.playback_mode = "sync"
        self._sync_start_retry_count = 0
        self._sync_start_token += 1
        sync_token = self._sync_start_token
        self._launch_sync_playback(video_position, clip_end, song_position)
        QTimer.singleShot(
            SYNC_START_VERIFY_MS,
            lambda token=sync_token, vp=video_position, ce=clip_end, sp=song_position: (
                self._verify_sync_playback_started(token, vp, ce, sp)
            ),
        )
        self._update_action_availability()
        end_label = format_ms(clip_end) if clip_end is not None else "video end"
        self.statusBar().showMessage(
            f"Playing {track.path.name} from {format_ms(song_position)} with the video at "
            f"{format_ms(video_position)} to {end_label}."
        )

    def _start_sync_playback(self) -> None:
        self._pause_all(update_status=False)
        clip_start = self._clip_start_ms()
        clip_end = self._clip_end_ms()
        song_offset = self._song_offset_ms()
        track = self._current_track()
        if not track:
            self.statusBar().showMessage("Choose a song first.")
            return

        song_offset = self._safe_song_offset_ms()
        self._set_song_offset_ms(song_offset)
        self.playback_mode = "sync"
        self._sync_start_retry_count = 0
        self._sync_start_token += 1
        sync_token = self._sync_start_token
        self._launch_sync_playback(clip_start, clip_end, song_offset)
        QTimer.singleShot(
            SYNC_START_VERIFY_MS,
            lambda token=sync_token, cs=clip_start, ce=clip_end, so=song_offset: (
                self._verify_sync_playback_started(token, cs, ce, so)
            ),
        )
        self._update_action_availability()
        end_label = format_ms(clip_end) if clip_end is not None else "video end"
        self.statusBar().showMessage(
            f"Playing {track.path.name} from {format_ms(song_offset)} against the clip "
            f"{format_ms(clip_start)} to {end_label}."
        )

    def _launch_sync_playback(self, video_position: int, clip_end: int | None, song_offset: int) -> None:
        self.video_audio_output.setMuted(self.mute_video_checkbox.isChecked())
        self.video_player.setPosition(video_position)
        self.music_player.setPosition(song_offset)
        self.video_player.play()
        self.music_player.play()
        if clip_end is not None:
            self.clip_timer.start()

    def _verify_sync_playback_started(
        self,
        token: int,
        video_position: int,
        clip_end: int | None,
        song_offset: int,
    ) -> None:
        if token != self._sync_start_token or self.playback_mode != "sync":
            return

        video_playing = (
            self.video_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        )
        audio_playing = (
            self.music_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        )

        if video_playing and audio_playing:
            return

        if self._sync_start_retry_count >= SYNC_START_MAX_RETRIES:
            return

        self._sync_start_retry_count += 1
        self._launch_sync_playback(video_position, clip_end, song_offset)
        QTimer.singleShot(
            SYNC_START_VERIFY_MS,
            lambda retry_token=token, vp=video_position, ce=clip_end, so=song_offset: (
                self._verify_sync_playback_started(retry_token, vp, ce, so)
            ),
        )

    def _pause_all(self, message: str | None = None, update_status: bool = True) -> None:
        self.clip_timer.stop()
        self.video_player.pause()
        self.music_player.pause()
        self.playback_mode = "stopped"
        self._update_action_availability()
        if update_status and message:
            self.statusBar().showMessage(message)

    def _monitor_clip_end(self) -> None:
        if self.playback_mode != "sync":
            self.clip_timer.stop()
            return

        clip_end = self._clip_end_ms()
        if clip_end is None:
            self.clip_timer.stop()
            return

        if self.video_player.position() >= clip_end:
            self._pause_all("Clip reached the configured end point.")
            self.video_player.setPosition(clip_end)

    def _on_video_duration_changed(self, duration: int) -> None:
        max_seconds = max(duration / 1000, 0.0)
        self.video_position_slider.setRange(0, max(duration, 0))
        self.clip_start_spin.setRange(0.0, max_seconds)
        self.clip_end_spin.setRange(0.0, max_seconds)

        if not self.limit_clip_checkbox.isChecked():
            with QSignalBlocker(self.clip_end_spin):
                self.clip_end_spin.setValue(max_seconds)

        self._clamp_clip_spins()
        self._update_clip_summary()
        self._update_video_time_label(self.video_player.position(), duration)

    def _on_video_position_changed(self, position: int) -> None:
        if not self._scrubbing_video:
            self.video_position_slider.setValue(position)
        self._update_video_time_label(position, self.video_player.duration())

    def _on_video_media_status_changed(self, status: QMediaPlayer.MediaStatus) -> None:
        if status in READY_MEDIA_STATUSES:
            self.video_ready = True
            self._run_pending_action_if_ready()
        elif status == QMediaPlayer.MediaStatus.EndOfMedia:
            if self.playback_mode == "video_preview":
                self._pause_all("Video preview reached the end.")
            elif self.playback_mode == "sync":
                self._pause_all("The video ended.")

        self._update_action_availability()

    def _on_video_error(self, _error: QMediaPlayer.Error) -> None:
        self.video_ready = False
        self.pending_action = None
        error_text = self.video_player.errorString() or "The video file could not be played."
        self.statusBar().showMessage(error_text)
        self._update_action_availability()

    def _on_song_duration_changed(self, duration: int) -> None:
        max_offset = self._max_song_offset_ms(duration)
        self.song_offset_spin.setRange(0.0, max_offset / 1000)
        self.song_playhead_slider.setRange(0, max(duration, 0))
        saved_offset = min(self._pending_song_offset_ms, max_offset)
        self._set_song_offset_ms(saved_offset)
        if self.playback_mode != "sync":
            self.music_player.setPosition(saved_offset)
            self._update_song_playhead_display(saved_offset, duration)
        self._update_song_summary()

    def _on_song_position_changed(self, position: int) -> None:
        if self._scrubbing_song_playhead:
            return
        self._update_song_playhead_display(position, self.music_player.duration())

    def _on_song_media_status_changed(self, status: QMediaPlayer.MediaStatus) -> None:
        if status in READY_MEDIA_STATUSES:
            self.audio_ready = True
            self._run_pending_action_if_ready()
        elif status == QMediaPlayer.MediaStatus.EndOfMedia:
            if self.playback_mode == "song_preview":
                self._pause_all("Song preview reached the end.")
            elif self.playback_mode == "sync":
                self._pause_all("The song ended before the clip finished.")

        self._update_song_summary()
        self._update_action_availability()

    def _on_song_error(self, _error: QMediaPlayer.Error) -> None:
        self.audio_ready = False
        self.pending_action = None
        error_text = self.music_player.errorString() or "The song file could not be played."
        self.statusBar().showMessage(error_text)
        self._update_action_availability()

    def _on_limit_clip_toggled(self, checked: bool) -> None:
        self.clip_end_spin.setEnabled(checked)
        self._update_clip_summary()

    def _on_song_offset_spin_changed(self, value: float) -> None:
        self._set_song_offset_ms(int(round(value * 1000)))

    def _on_song_playhead_pressed(self) -> None:
        self._scrubbing_song_playhead = True

    def _on_song_playhead_released(self) -> None:
        self._scrubbing_song_playhead = False
        self._seek_song_to_position(self.song_playhead_slider.value())

    def _on_song_playhead_value_changed(self, value: int) -> None:
        if self._scrubbing_song_playhead:
            self._update_song_playhead_display(value, self.music_player.duration())

    def _set_song_start_from_playhead(self) -> None:
        track = self._current_track()
        if track is None:
            self.statusBar().showMessage("Choose a song first.")
            return

        playhead_position = self.song_playhead_slider.value()
        safe_position = max(0, min(playhead_position, self._max_song_offset_ms()))
        self._set_song_offset_ms(safe_position)
        self._update_track_details()
        self.statusBar().showMessage(
            f"Saved {track.path.name} start point at {format_ms(safe_position)}."
        )

    def _seek_song_to_position(self, position_ms: int) -> int:
        safe_position = max(0, min(position_ms, max(self.music_player.duration(), 0)))
        self.music_player.setPosition(safe_position)
        self._update_song_playhead_display(safe_position, self.music_player.duration())
        return safe_position

    def _set_song_offset_ms(self, value: int) -> None:
        max_offset = self._max_song_offset_ms()
        safe_value = max(0, min(value, max_offset))
        with QSignalBlocker(self.song_offset_spin):
            self.song_offset_spin.setValue(safe_value / 1000)
        self._pending_song_offset_ms = safe_value
        track = self._current_track()
        if track is not None:
            self.song_offset_by_path_ms[track.path] = safe_value
        self.song_waveform_widget.set_positions(
            self.music_player.position(),
            self.music_player.duration(),
            safe_value,
        )
        self._update_song_summary()

    def _update_song_offset_controls_for_loading_track(self) -> None:
        with QSignalBlocker(self.song_offset_spin):
            self.song_offset_spin.setValue(self._pending_song_offset_ms / 1000)
        self.song_waveform_widget.set_positions(0, 0, self._pending_song_offset_ms)

    def _update_song_playhead_display(self, position: int, duration: int) -> None:
        safe_position = max(0, min(position, max(duration, 0)))
        if not self._scrubbing_song_playhead:
            with QSignalBlocker(self.song_playhead_slider):
                self.song_playhead_slider.setValue(safe_position)
        self.song_playhead_time_label.setText(
            f"{format_ms(safe_position)} / {format_ms(duration)}"
        )
        self.song_waveform_widget.set_positions(
            safe_position,
            duration,
            self._song_offset_ms(),
        )

    def _song_offset_ms(self) -> int:
        return int(round(self.song_offset_spin.value() * 1000))

    def _max_song_offset_ms(self, duration: int | None = None) -> int:
        safe_duration = self.music_player.duration() if duration is None else duration
        return max(0, safe_duration - PLAYBACK_END_GUARD_MS)

    def _safe_song_offset_ms(self) -> int:
        return min(self._song_offset_ms(), self._max_song_offset_ms())

    def _clip_start_ms(self) -> int:
        return int(round(self.clip_start_spin.value() * 1000))

    def _clip_end_ms(self) -> int | None:
        if not self.limit_clip_checkbox.isChecked():
            return None
        return int(round(self.clip_end_spin.value() * 1000))

    def _set_clip_start_from_current_position(self) -> None:
        if not self.video_path:
            self.statusBar().showMessage("Choose a video file first.")
            return
        self.clip_start_spin.setValue(self.video_player.position() / 1000)
        self._update_clip_summary()

    def _set_clip_end_from_current_position(self) -> None:
        if not self.video_path:
            self.statusBar().showMessage("Choose a video file first.")
            return
        self.limit_clip_checkbox.setChecked(True)
        self.clip_end_spin.setValue(self.video_player.position() / 1000)
        self._update_clip_summary()

    def _clamp_clip_spins(self) -> None:
        duration_seconds = self.video_player.duration() / 1000
        start_value = min(self.clip_start_spin.value(), duration_seconds)
        with QSignalBlocker(self.clip_start_spin):
            self.clip_start_spin.setValue(start_value)

        if self.limit_clip_checkbox.isChecked():
            end_value = min(max(self.clip_end_spin.value(), 0.0), duration_seconds)
            with QSignalBlocker(self.clip_end_spin):
                self.clip_end_spin.setValue(end_value)

    def _update_video_time_label(self, position: int, duration: int) -> None:
        self.video_time_label.setText(f"{format_ms(position)} / {format_ms(duration)}")

    def _update_clip_summary(self) -> None:
        start = self._clip_start_ms()
        end = self._clip_end_ms()
        if end is not None and end <= start:
            message = "Clip end must be greater than clip start."
        else:
            end_text = format_ms(end) if end is not None else "video end"
            message = f"Clip will play from {format_ms(start)} to {end_text}."
        self.clip_summary_label.setText(message)

    def _update_song_summary(self) -> None:
        duration = self.music_player.duration()
        if self.current_track_index < 0 or duration <= 0:
            self.song_summary_label.setText("Choose a song to configure its starting point.")
            return
        playhead_ms = self.song_playhead_slider.value()
        self.song_summary_label.setText(
            f"Song start is {format_ms(self._song_offset_ms())}. "
            f"Playhead is {format_ms(playhead_ms)} of {format_ms(duration)}."
        )

    def _update_track_details(self) -> None:
        track = self._current_track()
        if track is None:
            self.current_song_name_label.setText("No song selected")
            self.current_song_path_label.setText("Choose a folder to build the playlist.")
            return
        possibility_status = "Yes" if track.path in self.possible_track_paths else "No"
        saved_offset = self.song_offset_by_path_ms.get(track.path, self._pending_song_offset_ms)
        self.current_song_name_label.setText(track.path.name)
        self.current_song_path_label.setText(
            f"{track.relative_label}\nGenre: {track.genre_label}\n"
            f"Second-pass pick: {possibility_status}\nSaved start offset: {format_ms(saved_offset)}"
        )

    def _update_possibility_controls(self) -> None:
        track = self._current_track()
        possibility_count = len(self.possible_track_paths)
        noun = "possibility" if possibility_count == 1 else "possibilities"
        self.possibility_summary_label.setText(
            f"{possibility_count} {noun} saved for the second pass."
        )

        with QSignalBlocker(self.possibility_checkbox):
            self.possibility_checkbox.setChecked(
                track is not None and track.path in self.possible_track_paths
            )

    def _current_track(self) -> Track | None:
        if self.current_track_index < 0 or self.current_track_index >= len(self.tracks):
            return None
        return self.tracks[self.current_track_index]

    def _on_video_slider_pressed(self) -> None:
        self._scrubbing_video = True
        if self.playback_mode == "sync":
            self._pause_all("Sync playback paused while seeking the video.")

    def _on_video_slider_released(self) -> None:
        self._scrubbing_video = False
        self.video_player.setPosition(self.video_position_slider.value())

    def _on_video_slider_value_changed(self, value: int) -> None:
        if self._scrubbing_video:
            self._update_video_time_label(value, self.video_player.duration())

    def _toggle_space_shortcut(self) -> None:
        if self.playback_mode == "stopped":
            self._request_resume_playback()
        else:
            self._pause_all("Playback paused.")

    def _toggle_playback_button(self) -> None:
        if self.playback_mode == "stopped":
            self._request_resume_playback()
        else:
            self._pause_all("Playback paused.")

    def _update_action_availability(self) -> None:
        has_video = self.video_path is not None
        has_tracks = bool(self.tracks)
        has_current_track = self._current_track() is not None
        is_playing = self.playback_mode != "stopped"

        self.preview_video_button.setEnabled(has_video)
        self.video_position_slider.setEnabled(has_video)
        self.clip_start_spin.setEnabled(has_video)
        self.set_clip_start_button.setEnabled(has_video)
        self.set_clip_end_button.setEnabled(has_video)
        self.limit_clip_checkbox.setEnabled(has_video)
        self.clip_end_spin.setEnabled(has_video and self.limit_clip_checkbox.isChecked())
        self.mute_video_checkbox.setEnabled(has_video)

        self.preview_song_button.setEnabled(has_current_track)
        self.sync_button.setEnabled(has_video and has_current_track)
        self.set_song_start_button.setEnabled(has_current_track)
        self.play_button.setEnabled(has_video and has_current_track)
        self.play_button.setText("Pause" if is_playing else "Play")
        self.previous_song_button.setEnabled(len(self.tracks) > 1)
        self.next_song_button.setEnabled(len(self.tracks) > 1)
        self.genre_filter_combo.setEnabled(bool(self.all_tracks))
        self.playlist_scope_combo.setEnabled(bool(self.all_tracks))
        self.possibility_checkbox.setEnabled(has_current_track)
        self.clear_possibilities_button.setEnabled(bool(self.possible_track_paths))
        self.song_offset_spin.setEnabled(has_current_track)
        self.song_playhead_slider.setEnabled(has_current_track)
        self.playlist_widget.setEnabled(has_tracks)


def run() -> int:
    app = QApplication.instance() or QApplication([])
    window = AudioAuditionWindow()
    window.show()
    return app.exec()
