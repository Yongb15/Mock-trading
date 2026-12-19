from __future__ import annotations

import html
from pathlib import Path
from datetime import date
from dataclasses import dataclass, field
from decimal import Decimal

from PySide6.QtCharts import QChart, QChartView, QDateTimeAxis, QLineSeries, QValueAxis
from PySide6.QtCore import QDateTime, QEvent, QModelIndex, QObject, QSize, QStandardPaths, QStringListModel, Qt, QTime, QTimer
from PySide6.QtGui import QColor, QFontMetrics, QKeySequence, QPainter, QPen, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QComboBox,
    QDialog,
    QCompleter,
    QFileDialog,
    QDoubleSpinBox,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..broker import PRICE_SLIPPAGE_LIMIT, AccountSummary, Broker, OrderEvent
from ..domain import (
    MAX_NOTE_LENGTH,
    MAX_ORDER_QUANTITY,
    Currency,
    LimitOrder,
    OrderStatus,
    Position,
    Quote,
    Side,
    Trade,
    TradingError,
    krw,
)
from ..history import AssetPoint, BenchmarkSeries, DailyCloseCache, load_asset_history, load_benchmarks
from ..market_data import PricePoint, is_valid_symbol
from ..export import write_trades_csv
from .. import allocation, symbols
from ..stats import TradeStats, trade_stats
from .allocation_bar import AllocationPanel
from ..market_rank import Market, MarketRanking, RankBy, Ranking
from ..watchlist import Watchlist, WatchRow
from . import format as fmt
from .theme import SERIES_COLORS, TEXT, style_axes, style_chart
from .worker import Worker

AUTO_REFRESH_MS = 60_000
CLOSE_WAIT_MS = 3_000
DEFAULT_INITIAL_CASH = 10_000_000
# 차트 기간(yfinance period, 버튼 글자). market_data.HISTORY_PERIODS 안에서만 고른다.
CHART_RANGES = [("1mo", "1개월"), ("3mo", "3개월"), ("1y", "1년"), ("5y", "5년")]
DEFAULT_CHART_RANGE = "3mo"
FIT_COLUMN_MAX = 280  # 내용에 맞추는 열의 최대 폭(긴 종목명이 다른 열을 밀어내지 않게)


@dataclass
class _QuoteView:
    quote: Quote
    history: list[PricePoint]
    max_buy: int
    held: int
    fx_rate: Decimal
    watched: bool = False
    pending_sell: int = 0
    period: str | None = None  # history가 어느 차트 기간 것인지. None이면 이번 조회는 이력을 받지 않았다


@dataclass
class _PortfolioView:
    summary: AccountSummary
    positions: list[Position]
    trades: list[Trade]
    notes: dict[int, str] = field(default_factory=dict)  # 거래 번호 → 매매 메모


def _plain_label(text: str) -> QLabel:
    """종목명처럼 외부에서 온 문자열은 <a>, <img> 같은 태그가 해석되지 않게 일반 텍스트로만 표시한다."""
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setOpenExternalLinks(False)
    return label


def _order_button_style(color: str) -> str:
    # 배경색을 직접 지정하면 비활성 상태도 같은 색으로 보이므로 :disabled 모양을 따로 둔다.
    return (
        f"QPushButton {{ background: {color}; color: white; border-radius: 14px; padding: 12px;"
        " font-size: 16px; font-weight: 700; border: 2px solid transparent; }"
        # 빨강·파랑 위에서도 보이도록 포커스 테두리는 어두운 색
        "QPushButton:focus { border: 2px solid #191F28; }"
        "QPushButton:disabled { background: #E5E8EB; color: #8B95A1; }"
    )


def _confirm(parent: QWidget, title: str, text: str) -> bool:
    box = QMessageBox(QMessageBox.Question, title, text, QMessageBox.Yes | QMessageBox.No, parent)
    box.setTextFormat(Qt.PlainText)
    box.setDefaultButton(QMessageBox.No)
    return box.exec() == QMessageBox.Yes


def _warn(parent: QWidget, title: str, text: str) -> None:
    box = QMessageBox(QMessageBox.Warning, title, text, QMessageBox.Ok, parent)
    box.setTextFormat(Qt.PlainText)
    box.exec()


def _reset_chart(chart: QChart) -> None:
    """시리즈와 축을 모두 지운다. removeAxis는 차트에서 떼기만 해서, 지우지 않으면 보기를 바꿀 때
    이전 축(눈금·제목)이 새 축과 겹쳐 그려진다."""
    chart.removeAllSeries()
    for axis in chart.axes():
        chart.removeAxis(axis)
        axis.deleteLater()


def _item(text: str, *, align_right: bool = False, color: str = "") -> QTableWidgetItem:
    item = QTableWidgetItem(text)
    if align_right:
        item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
    if color:
        item.setForeground(QColor(color))
    return item


class FitLabel(QLabel):
    """큰 숫자 라벨: 칸이 좁으면 글자를 줄여 한 줄에 다 보이게 한다.

    보통 QLabel은 글자 폭이 곧 최소 폭이라, 10자리 금액이 들어오면 창 전체의 최소 폭이 화면보다 커진다
    (Mock_QA RM3). 이 라벨은 최소 폭을 고정값으로 두고, 그보다 좁아지면 글자 크기를 비율대로 줄인다.
    같은 줄의 라벨끼리 peers로 묶으면 가장 많이 줄어야 하는 라벨에 맞춰 함께 줄어 크기가 들쭉날쭉하지 않다.
    읽을 수 있는 크기(MIN_PIXEL) 아래로는 줄이지 않고, 그래도 넘치면 앞쪽(큰 자리)을 …로 생략하고
    전체 값을 툴팁으로 보여 준다 — 금액 끝자리가 말없이 잘려 보이는 게 가장 나쁜 경우라서(Mock_QA S1·S2).
    """

    MIN_PIXEL = 12
    MIN_POINT = 9.0

    def __init__(self, text: str = "", *, min_width: int = 120) -> None:
        super().__init__(text)
        self._min_width = min_width
        self.peers: list[FitLabel] = [self]

    def minimumSizeHint(self) -> QSize:  # noqa: N802 (Qt 이름 규칙)
        return QSize(self._min_width, super().minimumSizeHint().height())

    def setText(self, text: str) -> None:  # noqa: N802 (Qt 이름 규칙)
        super().setText(text)
        for peer in self.peers:  # 한 칸이 길어지면 같은 줄의 다른 칸도 다시 맞춘다
            peer._refresh_tooltip()
            peer.update()

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt 이름 규칙)
        super().resizeEvent(event)
        for peer in self.peers:
            peer._refresh_tooltip()

    def _refresh_tooltip(self) -> None:
        """생략해서 보일 때만 전체 값을 툴팁으로(툴팁은 HTML로 해석될 수 있어 이스케이프)."""
        font = self.fitted_font()
        elided = font != self.font() and self.shown_text(font) != self.text()
        self.setToolTip(f"<p style='white-space:pre'>{html.escape(self.text())}</p>" if elided else "")

    def _ratio(self) -> float:
        needed = self.fontMetrics().horizontalAdvance(self.text())
        available = self.contentsRect().width()
        return 1.0 if needed <= available or needed == 0 else available / needed

    def fitted_font(self):
        """지금 폭에 맞춘 글꼴(넉넉하면 원래 글꼴 그대로)."""
        font = self.font()
        ratio = min(peer._ratio() for peer in self.peers)
        if ratio >= 1.0:
            return font
        if font.pixelSize() > 0:
            font.setPixelSize(max(self.MIN_PIXEL, int(font.pixelSize() * ratio)))
        else:
            font.setPointSizeF(max(self.MIN_POINT, font.pointSizeF() * ratio))
        return font

    def shown_text(self, font) -> str:
        """이 글꼴로 칸에 들어가는 글자(넘치면 앞쪽을 …로 생략).

        부호(+/-)는 생략하지 않고 남긴다 — 지우면 손실이 이익처럼 읽힌다(Mock_QA E1).
        """
        metrics = QFontMetrics(font)
        text, width = self.text(), self.contentsRect().width()
        if metrics.horizontalAdvance(text) <= width:
            return text
        sign = text[0] if text[:1] in ("+", "-") else ""
        return sign + metrics.elidedText(text[len(sign):], Qt.ElideLeft, width - metrics.horizontalAdvance(sign))

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt 이름 규칙)
        font = self.fitted_font()
        if font == self.font():
            super().paintEvent(event)
            return
        painter = QPainter(self)
        painter.setFont(font)
        painter.setPen(self.palette().color(self.foregroundRole()))
        painter.drawText(self.contentsRect(), int(self.alignment()), self.shown_text(font))


class _ImeSearchFilter(QObject):
    """한글은 조합 중인 글자가 text()에 아직 없어 "삼성"을 치는 동안 "삼"으로만 찾게 된다.
    입력기 이벤트에서 조합 중인 글자까지 붙여 바로 찾는다."""

    def __init__(self, suggest, parent=None) -> None:
        super().__init__(parent)
        self._suggest = suggest

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 (Qt 이름 규칙)
        if event.type() == QEvent.InputMethod:
            text, cursor = watched.text(), watched.cursorPosition()
            if watched.hasSelectedText():  # 선택한 글자는 새로 친 글자로 바뀐다
                start = watched.selectionStart()
                text, cursor = text[:start] + text[start + len(watched.selectedText()):], start
            typing = event.commitString() + event.preeditString()
            if typing:
                self._suggest(text[:cursor] + typing + text[cursor:])
        return False  # 입력 처리는 그대로


class MainWindow(QMainWindow):
    def __init__(self, broker: Broker, watchlist: Watchlist | None = None) -> None:
        super().__init__()
        self.broker = broker
        self.watchlist = watchlist or Watchlist(broker.repo, broker.provider)
        self.market_ranking = MarketRanking(broker.provider)
        # 주문·초기화·계좌·시세처럼 순서가 중요한 일은 한 줄로, 관심 종목·자산 추이처럼 읽기만 하는 느린 조회는
        # 따로 돌려 주문이 그 뒤에서 기다리지 않게 한다(DB는 Repository 잠금으로 직렬화된다).
        self.worker = Worker()
        self.reader = Worker(threads=2)
        self._view_generation = 0  # 계좌를 초기화할 때마다 올린다 → 초기화 전에 시작한 조회 결과는 버린다
        self.current: _QuoteView | None = None
        self._order_pending = False
        self._reset_pending = False
        self._watch_pending = False
        self._watch_loading = False
        self._portfolio_loading = False
        self._history_loading = False
        self._history_reload = False
        self._watch_reload = False
        self._rank_loading = False
        self._rank_reload = False
        self._rank_market = Market.KR
        self._chart_period = DEFAULT_CHART_RANGE
        self._history_mode = "amount"  # 자산 추이: 금액 / 시장과 비교(수익률)
        self._history_points: list[AssetPoint] = []
        self._benchmarks: list[BenchmarkSeries] = []
        self._benchmarks_loading = False  # 지수 ETF 수익률을 받는 중(금액 그래프는 먼저 그린다)
        self._benchmarks_reload = False   # 받는 중에 기간 시작·계좌가 바뀜 → 끝나면 최신 기간으로 한 번 더
        self._chart_loading = False  # 기간 버튼으로 차트를 받는 중
        self._chart_reload = False   # 받는 중에 기간이 또 바뀜 → 끝나면 한 번 더
        self._rank_by = RankBy.GAINERS
        self._orders_checking = False
        self._unseen_order_events = 0
        self._order_notice: QMessageBox | None = None
        self._history_cache = DailyCloseCache()

        self.setWindowTitle("모의투자")
        self.resize(1200, 780)
        self._build()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh_all)  # start()에서 계좌가 생긴 뒤 켠다

    # ------------------------------------------------------------------ 화면 구성
    def _build(self) -> None:
        """왼쪽 메뉴 + 오른쪽 페이지. 페이지는 탭 묶음(self.tabs)에 들어 있고 탭 줄은 숨긴 채 메뉴로 바꾼다."""
        root = QWidget()
        outer = QHBoxLayout(root)
        outer.setContentsMargins(12, 12, 16, 12)
        outer.setSpacing(16)

        content = QVBoxLayout()
        content.setSpacing(8)
        content.addWidget(self._build_pages(), 1)
        self.status = _plain_label("종목 이름이나 코드를 입력하세요. 예) 삼성전자, 005930, 애플, AAPL")
        self.status.setObjectName("status")
        content.addWidget(self.status)

        outer.addWidget(self._build_nav())
        outer.addLayout(content, 1)
        self.setCentralWidget(root)
        self._sync_nav()

    def _build_nav(self) -> QWidget:
        nav = QWidget()
        nav.setObjectName("nav")
        nav.setFixedWidth(168)
        layout = QVBoxLayout(nav)
        layout.setContentsMargins(4, 8, 4, 8)
        layout.setSpacing(4)
        brand = QLabel("모의투자")
        brand.setObjectName("brand")
        layout.addWidget(brand)
        layout.addSpacing(12)
        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        self.nav_buttons: list[QPushButton] = []
        for index in range(self.tabs.count()):
            button = QPushButton(self.tabs.tabText(index))
            button.setObjectName("navButton")
            button.setCheckable(True)
            button.clicked.connect(lambda _=False, i=index: self.tabs.setCurrentIndex(i))
            self.nav_group.addButton(button, index)
            self.nav_buttons.append(button)
            layout.addWidget(button)
        layout.addStretch(1)
        return nav

    def _sync_nav(self) -> None:
        """메뉴 버튼의 선택 표시와 글자(지정가 주문 건수 배지 포함)를 페이지 상태에 맞춘다."""
        if not hasattr(self, "nav_buttons"):
            return
        for index, button in enumerate(self.nav_buttons):
            button.setText(self.tabs.tabText(index))
            button.setChecked(index == self.tabs.currentIndex())
        # 포커스가 메뉴에 있는데 다른 페이지로 바뀌었으면(표에서 종목 열기 등) 포커스도 선택된 메뉴로 옮긴다.
        # 그대로 두면 이전 메뉴에 포커스 테두리가 남아 선택된 메뉴가 둘처럼 보인다.
        current = self.nav_buttons[self.tabs.currentIndex()]
        if any(b.hasFocus() for b in self.nav_buttons) and not current.hasFocus():
            current.setFocus(Qt.OtherFocusReason)

    def _build_summary(self) -> QWidget:
        box = QGroupBox("내 계좌")
        grid = QGridLayout(box)
        grid.setVerticalSpacing(6)
        self.summary_labels: dict[str, QLabel] = {}
        # 총자산은 첫 줄에 크게, 나머지 넷은 둘째 줄에. 다섯 개를 한 줄에 두면 9자리 금액에서 창 최소 폭이
        # 1,300px를 넘어 작은 노트북 화면에 안 들어간다(Mock_QA RM3).
        items = [("total", "총자산"), ("cash", "현금"), ("stock", "주식 평가"), ("return", "총 수익률"), ("realized", "실현 손익")]
        for index, (key, title) in enumerate(items):
            caption = QLabel(title)
            caption.setObjectName("caption")
            value = FitLabel("-", min_width=200 if key == "total" else 110)
            value.setObjectName("heroNumber" if key == "total" else "bigNumber")
            if key == "total":
                grid.addWidget(caption, 0, 0, 1, 4)
                grid.addWidget(value, 1, 0, 1, 4)
            else:
                grid.addWidget(caption, 2, index - 1)
                grid.addWidget(value, 3, index - 1)
            self.summary_labels[key] = value
        grid.setRowMinimumHeight(2, 28)  # 총자산 줄과 아래 줄 사이 여백
        row = [self.summary_labels[key] for key in ("cash", "stock", "return", "realized")]
        for label in row:
            label.peers = row

        buttons = QVBoxLayout()
        refresh = QPushButton("새로고침")
        refresh.clicked.connect(self.refresh_all)
        reset = QPushButton("계좌 초기화")
        reset.clicked.connect(self.reset_account)
        buttons.addWidget(refresh)
        buttons.addWidget(reset)
        holder = QWidget()
        holder.setLayout(buttons)
        grid.addWidget(holder, 0, 4, 2, 1)
        return box

    def _ask_note(self, name: str, current: str) -> tuple[str, bool]:
        """메모 입력 창. 외부에서 온 종목명은 창 제목(평문)에만 넣고, 안내 라벨도 평문으로 고정한다
        (QInputDialog 라벨은 기본이 AutoText라 HTML처럼 보이면 서식으로 그린다). 입력은 200자까지."""
        dialog = QInputDialog(self)
        dialog.setWindowTitle(f"매매 메모 — {name}")
        dialog.setLabelText(f"메모 ({MAX_NOTE_LENGTH}자까지, 비우면 지워요)")
        dialog.setTextValue(current)
        for label in dialog.findChildren(QLabel):
            label.setTextFormat(Qt.PlainText)
        for line in dialog.findChildren(QLineEdit):
            line.setMaxLength(MAX_NOTE_LENGTH)  # 붙여 넣은 긴 글이 조용히 잘려 저장되지 않게(Mock_QA TN2)
        accepted = dialog.exec() == QDialog.Accepted
        return dialog.textValue(), accepted

    def _edit_note(self, row: int) -> None:
        """거래 내역에서 메모를 남기거나 고친다(비우면 지움). 장부의 거래 기록 자체는 바뀌지 않는다."""
        first = self.trades_table.item(row, 0)
        if first is None or first.data(Qt.UserRole) is None:
            return
        trade_id = int(first.data(Qt.UserRole))
        name = self.trades_table.item(row, 2).text()
        current = self.trades_table.item(row, 8).text() if self.trades_table.item(row, 8) else ""
        text, ok = self._ask_note(name, current)
        if not ok:
            return

        def done(saved: str) -> None:
            self.status.setText("메모를 저장했어요" if saved else "메모를 지웠어요")
            self.load_portfolio()

        self.worker.run(lambda: self.broker.repo.set_note(trade_id, text), done, self._show_error)

    def _build_stats(self) -> QWidget:
        """매매 통계: 매도 한 건 한 건의 실현 손익(장부와 같은 이동평균 규칙)으로 연습 결과를 돌아본다."""
        box = QGroupBox("매매 통계")
        layout = QVBoxLayout(box)
        grid = QGridLayout()
        self.stats_labels: dict[str, QLabel] = {}
        items = [("profit", "실현 손익"), ("win_rate", "승률"), ("avg_win", "평균 이익"),
                 ("avg_loss", "평균 손실"), ("holding", "평균 보유")]
        for column, (key, title) in enumerate(items):
            caption = QLabel(title)
            caption.setObjectName("caption")
            value = FitLabel("-", min_width=90)
            value.setObjectName("bigNumber")
            grid.addWidget(caption, 0, column)
            grid.addWidget(value, 1, column)
            self.stats_labels[key] = value
        row = list(self.stats_labels.values())
        for label in row:
            label.peers = row
        layout.addLayout(grid)
        self.stats_note = _plain_label("매도한 거래가 생기면 결과를 보여 드려요.")
        self.stats_note.setObjectName("caption")
        self.stats_note.setWordWrap(True)  # 긴 종목명이 들어가도 창 최소 폭을 늘리지 않게
        layout.addWidget(self.stats_note)
        self.stats_table = self._table(["종목", "매도 횟수", "실현 손익"], fit=(0,))
        layout.addWidget(self.stats_table)
        return box

    def _show_stats(self, stats: TradeStats) -> None:
        def put(key: str, text: str, color: str = "") -> None:
            self.stats_labels[key].setText(text)
            self.stats_labels[key].setStyleSheet(f"color: {color};" if color else "")

        if not stats.sells:
            for key in self.stats_labels:
                put(key, "-")
            self.stats_note.setText("매도한 거래가 생기면 결과를 보여 드려요.")
            self.stats_table.setRowCount(0)
            self.stats_table.hide()
            return
        put("profit", fmt.signed_won(stats.total_profit), fmt.color_for(stats.total_profit))
        put("win_rate", f"{stats.win_rate:.1f}%  ({len(stats.wins)}/{stats.sells})")
        put("avg_win", fmt.signed_won(stats.average_win) if stats.average_win is not None else "-",
            fmt.color_for(stats.average_win))
        put("avg_loss", fmt.signed_won(stats.average_loss) if stats.average_loss is not None else "-",
            fmt.color_for(stats.average_loss))
        put("holding", f"{stats.average_holding_days}일")
        def describe(item) -> str:
            return f"{item.name} {fmt.signed_won(item.profit_krw)} ({fmt.percent(item.return_rate)})"

        best, worst = stats.best, stats.worst
        results = f"최고 {describe(best)}  ·  최저 {describe(worst)}" if stats.sells > 1 else describe(best)
        self.stats_note.setText(
            f"매도 {stats.sells}회  ·  {results}\n보유 기간은 평균 취득일(수량 가중)부터, 손익은 수수료·세금을 뺀 값입니다."
        )
        self.stats_table.setRowCount(len(stats.by_symbol))
        for row, result in enumerate(stats.by_symbol):
            values = [
                _item(f"{result.name} ({result.symbol})"),
                _item(f"{result.sells:,}", align_right=True),
                _item(fmt.signed_won(result.profit_krw), align_right=True, color=fmt.color_for(result.profit_krw)),
            ]
            for column, item in enumerate(values):
                self.stats_table.setItem(row, column, item)
        self._fit_columns(self.stats_table)
        # 표 높이는 행 수에 맞춘다(최대 4줄, 넘으면 스크롤) — 한두 줄일 때 빈 칸이 크게 남지 않게
        shown_rows = min(len(stats.by_symbol), 4)
        header = self.stats_table.horizontalHeader().sizeHint().height()
        self.stats_table.setFixedHeight(header + self.stats_table.verticalHeader().defaultSectionSize() * shown_rows + 4)
        self.stats_table.show()

    def _build_quote_panel(self) -> QWidget:
        panel = QWidget()
        panel.setObjectName("card")  # 흰 카드(theme.py)
        panel.setAttribute(Qt.WA_StyledBackground, True)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(20, 18, 20, 18)

        search = QHBoxLayout()
        self.symbol_input = QLineEdit()
        self.symbol_input.setPlaceholderText("종목 이름이나 코드 (삼성전자, 005930, 애플, AAPL)")
        self.symbol_input.setMaxLength(40)  # 목록에서 고른 "이름  코드"가 들어갈 만큼
        self.symbol_input.returnPressed.connect(self._enter_pressed)
        # 이름 자동 완성: 직접 찾은 결과(초성·한글 별칭 포함)를 그대로 보여 준다(QCompleter 자체 필터는 끔)
        self.symbol_matches = QStringListModel(self)
        self.symbol_completer = QCompleter(self.symbol_matches, self)
        self.symbol_completer.setCompletionMode(QCompleter.UnfilteredPopupCompletion)
        self.symbol_input.setCompleter(self.symbol_completer)
        self.symbol_completer.activated.connect(self._pick_symbol)
        self.symbol_input.textEdited.connect(self._suggest_symbols)
        self._ime_filter = _ImeSearchFilter(self._suggest_symbols, self)
        self.symbol_input.installEventFilter(self._ime_filter)
        lookup = QPushButton("조회")
        lookup.clicked.connect(self._enter_pressed)  # clicked(checked)가 load_quote의 symbol로 들어가지 않게(Mock_QA NS6)
        search.addWidget(self.symbol_input, 1)
        search.addWidget(lookup)
        layout.addLayout(search)

        self.name_label = _plain_label("-")
        self.name_label.setStyleSheet("font-size: 16px; font-weight: 600; color: #4E5968;")
        self.name_label.setWordWrap(True)
        self.price_label = QLabel("-")
        self.price_label.setStyleSheet("font-size: 32px; font-weight: 800;")
        self.change_label = QLabel("")
        name_row = QHBoxLayout()
        name_row.addWidget(self.name_label, 1)
        self.watch_button = QPushButton("☆ 관심")
        self.watch_button.setCheckable(True)
        self.watch_button.setEnabled(False)
        self.watch_button.clicked.connect(self.toggle_watch)
        name_row.addWidget(self.watch_button)
        layout.addLayout(name_row)
        layout.addWidget(self.price_label)
        layout.addWidget(self.change_label)

        order = QGroupBox("주문")
        order.setObjectName("flat")  # 카드 안의 묶음: 테두리·배경 없이
        form = QGridLayout(order)
        self.quantity = QSpinBox()
        self.quantity.setRange(1, MAX_ORDER_QUANTITY)
        self.quantity.valueChanged.connect(self._update_estimate)
        max_button = QPushButton("최대")
        max_button.clicked.connect(self._fill_max)
        self.order_type = QComboBox()
        self.order_type.addItems(["시장가", "지정가"])
        self.order_type.currentIndexChanged.connect(self._on_order_type_changed)
        self.limit_price = QDoubleSpinBox()
        self.limit_price.setRange(0, 1_000_000_000)
        self.limit_price.setGroupSeparatorShown(True)
        self.limit_price.setMinimumWidth(90)  # 최대값(10억) 자릿수 때문에 칸이 넓어져 창 최소 폭을 키우지 않게
        self.limit_price.setEnabled(False)
        self.limit_price.valueChanged.connect(self._update_estimate)
        self._limit_symbol: str | None = None
        form.addWidget(QLabel("주문 방식"), 0, 0)
        form.addWidget(self.order_type, 0, 1)
        form.addWidget(self.limit_price, 0, 2)
        form.addWidget(QLabel("수량"), 1, 0)
        form.addWidget(self.quantity, 1, 1)
        form.addWidget(max_button, 1, 2)

        self.estimate_label = QLabel("-")
        self.estimate_label.setWordWrap(True)
        self.held_label = QLabel("-")
        form.addWidget(QLabel("예상 금액"), 2, 0)
        form.addWidget(self.estimate_label, 2, 1, 1, 2)
        form.addWidget(QLabel("보유 / 최대 매수"), 3, 0)
        form.addWidget(self.held_label, 3, 1, 1, 2)

        self.buy_button = QPushButton("매수")
        self.buy_button.setStyleSheet(_order_button_style(fmt.UP_COLOR))
        self.buy_button.clicked.connect(lambda: self.place_order(Side.BUY))
        self.sell_button = QPushButton("매도")
        self.sell_button.setStyleSheet(_order_button_style(fmt.DOWN_COLOR))
        self.sell_button.clicked.connect(lambda: self.place_order(Side.SELL))
        self.note_input = QLineEdit()
        self.note_input.setMaxLength(MAX_NOTE_LENGTH)
        self.note_input.setPlaceholderText("메모 (선택) — 이 거래를 하는 이유")
        self.note_input.setAccessibleName("매매 메모")
        form.addWidget(QLabel("메모"), 4, 0)
        form.addWidget(self.note_input, 4, 1, 1, 2)
        form.addWidget(self.buy_button, 5, 0, 1, 2)
        form.addWidget(self.sell_button, 5, 2)
        layout.addWidget(order)
        layout.addStretch(1)

        self._set_order_enabled(False)
        return panel

    def _build_chart(self) -> QWidget:
        self.chart = QChart()
        style_chart(self.chart)
        self.chart.legend().hide()
        self.chart.setTitle("최근 3개월 종가")
        view = QChartView(self.chart)
        view.setFocusPolicy(Qt.NoFocus)  # 보기만 하는 차트는 Tab 순서에서 뺀다
        view.setRenderHint(QPainter.Antialiasing)

        holder = QWidget()
        layout = QVBoxLayout(holder)
        layout.setContentsMargins(0, 0, 0, 0)
        ranges = QHBoxLayout()
        ranges.addStretch(1)
        self.chart_range_group = QButtonGroup(self)
        self.chart_range_group.setExclusive(True)
        for period, label in CHART_RANGES:
            button = QPushButton(label)
            button.setObjectName("chipSmall")  # 차트 칸이 좁아도 창 최소 폭을 늘리지 않게 작은 버튼
            button.setCheckable(True)
            button.setChecked(period == self._chart_period)
            button.setProperty("value", period)
            button.setAccessibleName(f"차트 기간 {label}")
            # 기본 스타일의 버튼 최소 폭(약 80px)이 다섯 개 쌓여 창 최소 폭을 늘리지 않게 글자 폭 기준으로
            button.setMinimumWidth(button.fontMetrics().horizontalAdvance(label) + 24)
            self.chart_range_group.addButton(button)
            ranges.addWidget(button)
        self.chart_range_group.buttonClicked.connect(self._on_chart_range)
        layout.addLayout(ranges)
        layout.addWidget(view, 1)
        return holder

    def _chart_label(self, period: str | None = None) -> str:
        return dict(CHART_RANGES).get(period or self._chart_period, "")

    def _check_chart_range(self, period: str) -> None:
        for button in self.chart_range_group.buttons():
            button.setChecked(button.property("value") == period)

    def _on_chart_range(self, button: QPushButton) -> None:
        period = button.property("value")
        if period == self._chart_period:
            return  # 이미 그 기간(Mock_Sequrity CR2)
        self._chart_period = period
        self._load_chart()

    def _load_chart(self) -> None:
        """지금 고른 기간의 차트만 다시 받는다(시세·주문 정보는 그대로). 느린 조회라 읽기 전용 풀에서.

        받는 중에 기간을 또 바꾸면 끝난 뒤 마지막 기간만 한 번 더 받는다(연타해도 요청이 쌓이지 않게).
        """
        if not self.current:
            return  # 다음 조회부터 이 기간으로 받는다
        if self._chart_loading:
            self._chart_reload = True
            return
        self._chart_loading, self._chart_reload = True, False
        quote, period = self.current.quote, self._chart_period
        self.status.setText(f"{quote.symbol} {self._chart_label(period)} 차트를 불러오는 중...")

        def finish() -> None:
            self._chart_loading = False
            current = self.current
            if self._chart_reload or (current and current.period != self._chart_period):
                self._chart_reload = False
                self._load_chart()

        def done(history: list[PricePoint]) -> None:
            # 그사이 다른 종목을 열었거나 기간을 또 바꿨으면 이 결과는 버린다
            if self.current and self.current.quote.symbol == quote.symbol and self._chart_period == period:
                self.current.history, self.current.period = history, period
                self._draw_chart(self.current.quote, history, period)
                self.status.setText(f"{quote.symbol} {self._chart_label(period)} 차트")
            finish()

        def failed(message: str) -> None:
            # 버튼은 화면에 실제로 그려진 기간으로 되돌린다(Mock_QA CR5). 여기서 바로 다시 시도하지는 않는다.
            # 화면에 이 종목 이력이 아예 없으면 다음 자동 갱신(60초) 때 _show_quote가 한 번 더 받는다.
            shown = self.current.period if self.current and self.current.period else DEFAULT_CHART_RANGE
            if self._chart_period == period:
                self._chart_period = shown
                self._check_chart_range(shown)
            self._show_error(f"{self._chart_label(period)} 차트를 받지 못했어요: {message}")
            if not self._chart_reload:
                self._chart_loading = False
                return
            finish()

        self.reader.run(lambda: self.broker.provider.get_history(quote.symbol, period), done, failed)

    def _build_rank_page(self) -> QWidget:
        page = self.rank_page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(10)

        controls = QHBoxLayout()
        self.rank_market_group = QButtonGroup(self)
        self.rank_by_group = QButtonGroup(self)
        for group, options, current in (
            (self.rank_market_group, [(Market.KR, "한국"), (Market.US, "미국")], self._rank_market),
            (self.rank_by_group, [(RankBy.GAINERS, "급상승"), (RankBy.LOSERS, "급하락"), (RankBy.VOLUME, "거래량")],
             self._rank_by),
        ):
            group.setExclusive(True)
            for value, label in options:
                button = QPushButton(label)
                button.setObjectName("chip")
                button.setCheckable(True)
                button.setChecked(value is current)
                button.setProperty("value", value.value)
                group.addButton(button)
                controls.addWidget(button)
            controls.addSpacing(16)
        self.rank_market_group.buttonClicked.connect(self._on_rank_option)
        self.rank_by_group.buttonClicked.connect(self._on_rank_option)
        controls.addStretch(1)
        refresh = QPushButton("새로 받기")
        refresh.clicked.connect(self._force_refresh_ranking)
        controls.addWidget(refresh)
        layout.addLayout(controls)

        self.rank_info = _plain_label("-")
        self.rank_info.setObjectName("caption")
        self.rank_info.setWordWrap(True)
        layout.addWidget(self.rank_info)

        self.rank_table = self._table(["순위", "종목", "코드", "현재가", "전일 대비", "거래량"])
        self.rank_table.itemActivated.connect(lambda item: self._open_ranked(item.row()))
        layout.addWidget(self.rank_table, 1)
        return page

    def _build_pages(self) -> QWidget:
        tabs = QTabWidget()
        tabs.tabBar().hide()  # 페이지 전환은 왼쪽 메뉴로
        # 숨긴 탭 줄이 포커스를 받으면 Tab이 메뉴에서 빠져나가지 못한다(키보드 트랩) → 둘 다 포커스를 받지 않게
        tabs.setFocusPolicy(Qt.NoFocus)
        tabs.tabBar().setFocusPolicy(Qt.NoFocus)
        self.tabs = tabs

        # 내 계좌: 요약 카드 + 보유 종목
        account_page = self.account_page = QWidget()
        account_layout = QVBoxLayout(account_page)
        account_layout.setContentsMargins(0, 0, 0, 0)
        account_layout.setSpacing(12)
        account_layout.addWidget(self._build_summary())
        allocation_box = QGroupBox("자산 구성")
        allocation_layout = QVBoxLayout(allocation_box)
        self.allocation_panel = AllocationPanel()
        allocation_layout.addWidget(self.allocation_panel)
        account_layout.addWidget(allocation_box)
        holdings_box = QGroupBox("보유 종목")
        holdings_layout = QVBoxLayout(holdings_box)
        holdings_layout.setContentsMargins(8, 8, 8, 8)

        # 주식 주문: 시세·주문 + 차트
        order_page = self.order_page = QSplitter(Qt.Horizontal)
        order_page.addWidget(self._build_quote_panel())
        order_page.addWidget(self._build_chart())
        order_page.setSizes([400, 800])

        self.holdings_table = self._table(["종목", "코드", "수량", "평균 단가", "현재가", "평가 금액", "평가 손익", "수익률"])
        # 더블클릭과 Enter 모두로 연다
        self.holdings_table.itemActivated.connect(lambda item: self._open_holding(item.row(), item.column()))
        self.trades_table = self._table(
            ["시간", "구분", "종목", "수량", "체결가", "환율", "체결 금액", "수수료", "메모"],
            fit=(0, 1, 2, 3, 4, 5, 6, 7),  # 금액이 잘리지 않게 메모 빼고 모두 내용 폭, 메모가 남는 폭을 쓴다
        )
        self.trades_table.itemActivated.connect(lambda item: self._edit_note(item.row()))  # 더블클릭·Enter
        self.watch_table = self._table(["종목", "코드", "현재가", "전일 대비"])
        self.watch_table.itemActivated.connect(lambda item: self._open_watch(item.row(), item.column()))
        QShortcut(QKeySequence.Delete, self.watch_table, self._remove_selected_watch, context=Qt.WidgetShortcut)
        watch_tab = self.watch_tab = QWidget()
        watch_layout = QVBoxLayout(watch_tab)
        watch_layout.setContentsMargins(0, 0, 0, 0)
        watch_layout.addWidget(self.watch_table, 1)
        remove = QPushButton("선택한 종목 빼기 (Delete)")
        remove.clicked.connect(self._remove_selected_watch)
        watch_layout.addWidget(remove, 0, Qt.AlignRight)
        holdings_layout.addWidget(self.holdings_table, 1)
        account_layout.addWidget(holdings_box, 1)
        tabs.addTab(account_page, "내 계좌")
        tabs.addTab(order_page, "주식 주문")
        tabs.addTab(self._build_rank_page(), "시장 순위")
        trades_page = self.trades_page = QWidget()
        trades_layout = QVBoxLayout(trades_page)
        trades_layout.setContentsMargins(0, 0, 0, 0)
        trades_layout.addWidget(self._build_stats())
        trades_layout.addWidget(self.trades_table, 1)
        export = QPushButton("CSV로 내보내기")
        export.clicked.connect(self.export_trades)
        trades_layout.addWidget(export, 0, Qt.AlignRight)
        tabs.addTab(trades_page, "거래 내역")
        tabs.addTab(watch_tab, "관심 종목")

        history_tab = self.history_tab = QWidget()
        history_layout = QVBoxLayout(history_tab)
        history_layout.setContentsMargins(0, 0, 0, 0)
        self.history_label = _plain_label("-")
        history_top = QHBoxLayout()
        history_top.addWidget(self.history_label, 1)
        # 금액(원)과 수익률(%)은 단위가 달라 한 차트에 축 두 개로 그리지 않고, 보기를 바꾼다
        self.history_mode_group = QButtonGroup(self)
        self.history_mode_group.setExclusive(True)
        for mode, label in (("amount", "금액"), ("compare", "시장과 비교")):
            button = QPushButton(label)
            button.setObjectName("chipSmall")
            button.setCheckable(True)
            button.setChecked(mode == self._history_mode)
            button.setProperty("value", mode)
            button.setAccessibleName(f"자산 추이 보기: {label}")
            button.setMinimumWidth(button.fontMetrics().horizontalAdvance(label) + 24)
            self.history_mode_group.addButton(button)
            history_top.addWidget(button)
        self.history_mode_group.buttonClicked.connect(self._on_history_mode)
        history_layout.addLayout(history_top)
        self.history_chart = QChart()
        style_chart(self.history_chart)
        self.history_chart.setTitle("날짜별 총자산")
        history_view = self.history_view = QChartView(self.history_chart)
        history_view.setFocusPolicy(Qt.NoFocus)
        history_view.setRenderHint(QPainter.Antialiasing)
        history_layout.addWidget(history_view, 1)
        tabs.addTab(history_tab, "자산 추이")

        orders_tab = self.orders_tab = QWidget()
        orders_layout = QVBoxLayout(orders_tab)
        orders_layout.setContentsMargins(0, 0, 0, 0)
        self.orders_table = self._table(["번호", "주문 시각", "구분", "종목", "수량", "지정가", "상태", "비고"], fit=(1, 3))
        QShortcut(QKeySequence.Delete, self.orders_table, self._cancel_selected_orders, context=Qt.WidgetShortcut)
        orders_layout.addWidget(self.orders_table, 1)
        cancel = QPushButton("선택한 대기 주문 취소 (Delete)")
        cancel.clicked.connect(self._cancel_selected_orders)
        orders_layout.addWidget(cancel, 0, Qt.AlignRight)
        tabs.addTab(orders_tab, "지정가 주문")

        tabs.currentChanged.connect(lambda _: self._load_visible_tab())
        tabs.currentChanged.connect(lambda _: self.tabs.currentWidget() is self.orders_tab and self._clear_order_badge())
        tabs.currentChanged.connect(lambda _: self._sync_nav())
        return tabs

    @staticmethod
    def _table(headers: list[str], *, fit: tuple[int, ...] = ()) -> QTableWidget:
        """fit: 내용 길이에 맞출 열(시각·종목명처럼 잘리면 안 되는 열). 나머지 열은 남은 폭을 나눠 쓴다.
        fit 열은 채운 뒤 _fit_columns로 FIT_COLUMN_MAX까지만 넓힌다(더 길면 말줄임 + 툴팁)."""
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        for column, header in enumerate(headers):  # 좁은 창에서 머리글이 잘려도 마우스를 올리면 보이게
            table.horizontalHeaderItem(column).setToolTip(header)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.verticalHeader().hide()
        table.verticalHeader().setDefaultSectionSize(44)
        table.setShowGrid(False)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        for column in fit:
            table.horizontalHeader().setSectionResizeMode(column, QHeaderView.Interactive)
        table.fit_columns = fit
        return table

    @staticmethod
    def _fit_columns(table: QTableWidget) -> None:
        for column in table.fit_columns:
            table.resizeColumnToContents(column)
            table.setColumnWidth(column, min(table.columnWidth(column), FIT_COLUMN_MAX))
            for row in range(table.rowCount()):
                item = table.item(row, column)
                if item is not None:
                    # 툴팁은 HTML처럼 보이면 서식으로 그리므로, 이스케이프한 뒤 태그로 감싸 글자 그대로 보이게 한다
                    item.setToolTip("<p style='white-space:pre'>" + html.escape(item.text()) + "</p>")

    # ------------------------------------------------------------------ 시작 / 계좌
    def start(self) -> bool:
        """계좌가 없으면 기초 자금을 받는다. 취소하면 False → 호출한 쪽이 앱을 끝낸다.

        자동 갱신 타이머는 계좌가 생긴 뒤에만 켠다(입력창이 떠 있는 동안 갱신 작업이 돌지 않게).
        """
        if not self.broker.repo.has_account():
            self.show()
            if not self._ask_initial_cash():
                return False
        self.refresh_all()
        self.timer.start(AUTO_REFRESH_MS)
        return True

    def _ask_initial_cash(self) -> bool:
        """첫 실행 전용. 아직 작업 스레드에 아무 작업도 없으므로 화면 스레드에서 바로 계좌를 만든다."""
        title = "기초 자금 받기"
        text = "연습에 쓸 가상 기초 자금(원)을 입력하세요."
        while True:
            # QInputDialog.getInt는 32비트 정수라 20억까지만 받는다. 연습용으로는 충분하다.
            amount, ok = QInputDialog.getInt(self, title, text, DEFAULT_INITIAL_CASH, 100_000, 2_000_000_000, 1_000_000)
            if not ok:
                return False
            try:
                self.broker.open_account(amount)
                return True
            except Exception as error:
                _warn(self, title, str(error))

    def reset_account(self) -> None:
        if self._order_pending or self._reset_pending:
            self.status.setText("주문이나 초기화를 처리하는 중에는 계좌를 초기화할 수 없습니다.")
            return
        if not _confirm(self, "계좌 초기화", "보유 종목과 거래 내역이 모두 삭제됩니다. 계속할까요?"):
            return
        amount, ok = QInputDialog.getInt(
            self, "계좌 초기화", "새 기초 자금(원). 기존 거래 내역은 모두 지워집니다.",
            DEFAULT_INITIAL_CASH, 100_000, 2_000_000_000, 1_000_000,
        )
        if not ok:
            return

        # 초기화도 작업 스레드 대기열에 넣는다. 앞서 들어간 작업(시세 조회 등)이 모두 끝난 뒤 실행되고,
        # 그 결과가 초기화 뒤에 화면을 이전 계좌 상태로 되돌리지 않도록 current를 초기화 완료 시점에 비운다.
        symbol = self.current.quote.symbol if self.current else None

        def done(_: object) -> None:
            self._reset_pending = False
            self._view_generation += 1
            self.current = None
            self._set_order_enabled(False)
            self.status.setText(f"계좌를 {fmt.won(Decimal(amount))}으로 초기화했습니다.")
            self.refresh_all()
            if symbol:
                # 시세 패널의 "보유 N주 / 최대 M주"가 이전 계좌 값으로 남지 않게 새 계좌 기준으로 다시 불러온다.
                self.load_quote(symbol)

        def failed(message: str) -> None:
            self._reset_pending = False
            self._set_order_enabled(True)
            _warn(self, "계좌 초기화", message)

        # 초기화가 끝날 때까지 주문 버튼을 끈다. 그 사이 도착하는 시세 결과도 버튼을 다시 켜지 못한다.
        self._reset_pending = True
        self._set_order_enabled(False)
        self.status.setText("계좌를 초기화하는 중...")
        self.worker.run(lambda: self.broker.open_account(amount), done, failed)

    # ------------------------------------------------------------------ 데이터 불러오기
    def refresh_all(self) -> None:
        self.check_limit_orders()  # 체결이 계좌 갱신에 바로 반영되도록 맨 앞에
        self.load_portfolio()
        if self.current:
            # 과거 종가는 바뀌지 않으므로 자동 갱신은 시세만(이력은 종목을 열거나 기간을 바꿀 때만 받는다).
            # 주문 대기열에서 긴 기간 이력을 60초마다 받느라 주문이 기다리지 않게(Mock_Sequrity CR1, Mock_QA CR2)
            self.load_quote(self.current.quote.symbol, with_history=False)
        self.load_orders()
        # 관심 종목·자산 추이는 가장 덜 급하므로 맨 뒤에, 탭이 보일 때만.
        self._load_visible_tab()

    def _load_visible_tab(self) -> None:
        current = self.tabs.currentWidget()
        if current is self.watch_tab:
            self.load_watchlist()
        elif current is self.history_tab:
            self.load_asset_history()
        elif current is self.rank_page:
            self.load_ranking()

    def load_portfolio(self) -> None:
        if self._portfolio_loading:  # 직전 갱신이 아직 대기열에 있으면 또 넣지 않는다(느린 네트워크에서 쌓임 방지)
            return
        self._portfolio_loading = True

        def job() -> _PortfolioView:
            positions = self.broker.positions()
            repo = self.broker.repo
            return _PortfolioView(self.broker.summary(positions), positions, repo.trades(), repo.notes())

        def done(view: _PortfolioView) -> None:
            self._portfolio_loading = False
            self._show_portfolio(view)

        def failed(message: str) -> None:
            self._portfolio_loading = False
            self._show_error(message)

        self.worker.run(job, done, failed)

    def _suggest_symbols(self, text: str) -> None:
        matches = symbols.search(text)
        self.symbol_matches.setStringList([m.label for m in matches])
        if matches:
            self.symbol_completer.complete()
            # 첫 항목을 미리 고르지 않는다: 고르지 않고 Enter면 친 글자 그대로("AAP"가 AAPL로 바뀌지 않게)
            self.symbol_completer.popup().setCurrentIndex(QModelIndex())
        else:
            self.symbol_completer.popup().hide()

    def _enter_pressed(self) -> None:
        # 목록이 떠 있을 때의 Enter는 입력창(returnPressed)과 목록 양쪽에 전달된다.
        # 목록에서 항목을 골랐으면 목록 쪽(activated → _pick_symbol)만 조회하고(이중 조회 방지, Mock_QA NS1),
        # 고르지 않았으면 목록을 닫고 친 글자 그대로 조회한다.
        popup = self.symbol_completer.popup()
        if popup.isVisible():
            if popup.currentIndex().isValid():
                return
            popup.hide()
        self.load_quote()

    def _pick_symbol(self, label: str) -> None:
        symbol = symbols.resolve(label)
        self.symbol_input.setText(symbol)
        self.load_quote(symbol)

    def load_quote(self, symbol: str | None = None, *, with_history: bool = True) -> None:
        typed = symbol is None
        symbol = symbols.resolve(symbol or self.symbol_input.text())  # 이름이면 코드로
        if not symbol.strip():
            return
        if typed and not is_valid_symbol(symbol.strip().upper()):
            # 코드가 될 수 없는 글자(이름 일부): 후보가 하나면 그 종목, 여럿이면 고르게 한다(Mock_QA NS2)
            matches = symbols.search(symbol)
            if len(matches) == 1:
                symbol = matches[0].symbol
            elif matches:
                self.status.setText(f"'{symbol}'에 맞는 종목이 여러 개예요. 목록에서 골라 주세요.")
                self._suggest_symbols(symbol)
                return
        self.status.setText(f"{symbol} 시세를 불러오는 중...")
        period = self._chart_period if with_history else None

        def job() -> _QuoteView:
            quote = self.broker.provider.get_quote(symbol)
            history = self.broker.provider.get_history(quote.symbol, period) if period else []
            fx_rate = self.broker.fx_rate_for(quote.currency)
            held = self.broker.repo.holdings().get(quote.symbol)
            return _QuoteView(
                quote,
                history,
                self.broker.max_buy_quantity(quote),
                held.quantity if held else 0,
                fx_rate,
                self.watchlist.contains(quote.symbol),
                self.broker.pending_sell_quantity(quote.symbol),
                period,
            )

        self.worker.run(job, self._show_quote, self._show_error)

    # ------------------------------------------------------------------ 내보내기
    def export_trades(self) -> None:
        # OneDrive가 문서 폴더를 옮겨 둔 경우에도 실제 문서 폴더를 쓴다
        documents = QStandardPaths.writableLocation(QStandardPaths.DocumentsLocation) or str(Path.home())
        dialog = QFileDialog(self, "거래 내역 내보내기", documents, "CSV 파일 (*.csv)")
        dialog.setAcceptMode(QFileDialog.AcceptSave)
        dialog.setDefaultSuffix("csv")  # 확장자를 안 쓰면 .csv를 붙이고, 그 경로로 덮어쓰기를 확인한다
        dialog.selectFile(f"모의투자_거래내역_{date.today():%Y%m%d}.csv")
        if not self._run_save_dialog(dialog):
            return
        path = dialog.selectedFiles()[0]

        def job() -> int:
            try:
                return write_trades_csv(self.broker.repo.trades(), path, self.broker.repo.notes())
            except OSError:
                raise TradingError("파일을 저장할 수 없습니다. 같은 파일이 엑셀 등에서 열려 있지 않은지, 저장 위치를 확인하세요.") from None

        def done(count: int) -> None:
            self.status.setText(f"거래 {count}건을 내보냈습니다: {path}")

        def failed(message: str) -> None:
            _warn(self, "내보내기 실패", message)

        self.reader.run(job, done, failed)

    @staticmethod
    def _run_save_dialog(dialog: QFileDialog) -> bool:
        """테스트에서 바꿔 끼울 수 있게 대화상자 실행을 한곳에."""
        return dialog.exec() == QFileDialog.Accepted

    # ------------------------------------------------------------------ 시장 순위
    def _on_rank_option(self, _button=None) -> None:
        self._rank_market = Market(self.rank_market_group.checkedButton().property("value"))
        self._rank_by = RankBy(self.rank_by_group.checkedButton().property("value"))
        self.load_ranking()  # 기억해 둔 시세로 정렬만 다시(5분이 지났으면 새로 받음)

    def _force_refresh_ranking(self) -> None:
        wait = self.market_ranking.force_wait(self._rank_market)
        if wait > 0:
            self.status.setText(f"조금 전에 받았어요. {wait}초 뒤에 다시 받을 수 있어요.")
            return
        self.load_ranking(force=True)

    def load_ranking(self, *, force: bool = False) -> None:
        if self._rank_loading:
            self._rank_reload = True
            return
        self._rank_loading = True
        market, by = self._rank_market, self._rank_by
        self.rank_info.setText("시세를 받는 중...")

        def done(ranking: Ranking) -> None:
            self._rank_loading = False
            if (ranking.market, ranking.by) == (self._rank_market, self._rank_by):
                self._show_ranking(ranking)
            if self._rank_reload or (ranking.market, ranking.by) != (self._rank_market, self._rank_by):
                self._rank_reload = False
                self.load_ranking()  # 그 사이 시장·기준을 바꿨으면 바뀐 것으로 한 번 더

        def failed(message: str) -> None:
            self._rank_loading = False
            self._rank_reload = False
            self.rank_info.setText(message)

        # 느린 일괄 조회라 주문 대기열이 아니라 읽기 전용 작업 풀에서
        self.reader.run(lambda: self.market_ranking.ranking(market, by, force=force), done, failed)

    def _show_ranking(self, ranking: Ranking) -> None:
        market = "한국" if ranking.market is Market.KR else "미국"
        if ranking.priced == 0:
            # "조건에 맞는 종목 없음"과 구분: 아예 시세를 못 받은 상태
            self.rank_info.setText("시세를 받지 못했어요. 잠시 후 자동으로 다시 시도해요.")
        else:
            basis = f"{ranking.as_of:%m/%d} 종가 기준" if ranking.as_of else "최근 종가 기준"
            stale = " · 방금 새로 받지 못해 이전 값을 보여 주는 중" if ranking.last_failed else ""
            self.rank_info.setText(
                f"{market} 주요 종목 {ranking.universe_size}개 중 순위 (시장 전체 순위가 아님) · "
                f"시세 {ranking.priced}개 · {basis} ({ranking.fetched_at:%H:%M}에 받음){stale} · "
                "무료 시세는 약 15분 지연될 수 있어요"
            )
        self.rank_table.setRowCount(len(ranking.rows))
        for row, entry in enumerate(ranking.rows):
            color = fmt.color_for(entry.change_rate)
            values = [
                _item(str(entry.rank), align_right=True),
                _item(entry.name),
                _item(entry.symbol),
                _item(fmt.price(entry.price, entry.currency), align_right=True),
                _item(fmt.percent(entry.change_rate), align_right=True, color=color),
                _item(f"{entry.volume:,}" if entry.volume is not None else "-", align_right=True),
            ]
            for column, cell in enumerate(values):
                self.rank_table.setItem(row, column, cell)
        if not ranking.rows and ranking.priced:
            self.rank_info.setText(self.rank_info.text() + " · 조건에 맞는 종목이 없어요")

    def _open_ranked(self, row: int) -> None:
        symbol = self.rank_table.item(row, 2).text()
        self.tabs.setCurrentWidget(self.order_page)
        self.symbol_input.setText(symbol)
        self.load_quote(symbol)

    # ------------------------------------------------------------------ 자산 추이
    def load_asset_history(self) -> None:
        if self._history_loading:
            self._history_reload = True  # 진행 중인 조회는 이 요청 전 상태일 수 있으니 끝나면 한 번 더
            return
        self._history_loading = True

        generation = self._view_generation

        def job() -> list[AssetPoint]:
            # 지수는 여기서 기다리지 않는다: 금액 그래프를 먼저 그리고 지수는 _load_benchmarks로 이어서(Mock_QA BM2)
            return load_asset_history(self.broker.repo, self.broker.provider, date.today(), self._history_cache)

        def done(points: list[AssetPoint]) -> None:
            self._history_loading = False
            if generation != self._view_generation:
                self._load_visible_tab()  # 초기화 전 계좌의 결과 → 버리고 새 계좌로 다시
                return
            self._show_asset_history(points)  # 받은 결과는 먼저 보여 주고
            if points:
                self._load_benchmarks(points[0].day, generation)
            if self._history_reload:          # 그 사이 들어온 요청이 있었으면 한 번 더
                self._history_reload = False
                self.load_asset_history()

        def failed(message: str) -> None:
            self._history_loading = False
            self._history_reload = False
            self._show_error(message)

        self.reader.run(job, done, failed)

    def _on_history_mode(self, button: QPushButton) -> None:
        self._history_mode = button.property("value")
        self._draw_history()  # 이미 받은 값으로 다시 그린다(조회 없음)

    def _load_benchmarks(self, start: date, generation: int) -> None:
        """지수 ETF 수익률을 따로 받는다. 받는 중에 또 부르면 끝난 뒤 최신 기간으로 한 번 더 받는다."""
        if self._benchmarks_loading:
            self._benchmarks_reload = True
            return
        self._benchmarks_loading, self._benchmarks_reload = True, False
        if self._history_mode == "compare":
            self._draw_history()  # "받는 중" 안내

        def again() -> bool:
            """받는 중에 들어온 요청이 있었으면 지금 화면의 기간으로 한 번 더(Mock_QA HF1: 안내가 남지 않게)."""
            points = self._history_points
            if not self._benchmarks_reload or not points:
                self._benchmarks_reload = False
                return False
            self._load_benchmarks(points[0].day, self._view_generation)
            return True

        def done(benchmarks: list[BenchmarkSeries]) -> None:
            self._benchmarks_loading = False
            points = self._history_points
            # 그사이 계좌를 초기화했거나 기간 시작이 바뀌었으면 이 결과는 버린다
            if generation != self._view_generation or not points or points[0].day != start:
                self._benchmarks_reload = True  # 버리기만 하면 "받는 중"이 남는다 → 지금 기간으로 다시
            else:
                self._benchmarks = benchmarks
            if not again() and self._history_mode == "compare":
                self._draw_history()

        def failed(_message: str) -> None:
            self._benchmarks_loading = False
            if not again() and self._history_mode == "compare":
                self._draw_history()

        self.reader.run(
            lambda: load_benchmarks(self.broker.provider, start, date.today(), self._history_cache), done, failed
        )

    def _show_asset_history(self, points: list[AssetPoint], benchmarks: list[BenchmarkSeries] | None = None) -> None:
        """benchmarks를 주면 그것으로, 안 주면(금액을 먼저 그릴 때) 같은 기간의 지수는 그대로 둔다."""
        if benchmarks is None:
            same_start = self._history_points and points and self._history_points[0].day == points[0].day
            benchmarks = self._benchmarks if same_start else []
        self._history_points, self._benchmarks = points, benchmarks
        self._draw_history()

    def _clear_history_chart(self) -> None:
        """차트를 새로 만들어 끼운다. 축을 떼고 다시 붙이면(금액 ↔ 수익률) 떼어 낸 축의 눈금·격자가
        화면에 남아 새 축과 겹쳐 그려지는 일이 있어서, 이전 차트를 통째로 버린다."""
        old = self.history_chart
        chart = QChart()
        style_chart(chart)
        self.history_view.setChart(chart)
        self.history_chart = chart
        # setChart는 이전 차트의 소유권을 놓기만 하고 지우지 않는다 → 직접 지우지 않으면 갱신(60초)·전환마다
        # 시리즈·축이 붙은 차트가 하나씩 쌓인다(Mock_QA·Mock_Sequrity BM1)
        old.deleteLater()

    def _draw_history(self) -> None:
        self._clear_history_chart()
        points = self._history_points
        if not points:
            self.history_label.setText("-")
            self.history_label.setStyleSheet("")
            return
        if self._history_mode == "compare":
            self._draw_history_compare(points, self._benchmarks)
        else:
            self._draw_history_amount(points)

    def _draw_history_compare(self, points: list[AssetPoint], benchmarks: list[BenchmarkSeries]) -> None:
        """계좌를 연 날을 0%로 내 계좌와 지수 ETF의 수익률을 한 축(%)에 그린다."""
        chart = self.history_chart
        chart.setTitle("시장과 수익률 비교 (계좌를 연 날 = 0%)")
        lines = [("내 계좌", [(p.day, p.return_rate) for p in points], QColor(TEXT), 3)]
        for index, bench in enumerate(benchmarks):
            # 범주 색 2·3번(주황·청록): 1번 파랑은 이 앱에서 '하락' 색이라 내 계좌·지수에 쓰지 않는다
            lines.append((bench.name, bench.returns, QColor(SERIES_COLORS[1 + index]), 2))
        values = [0.0]
        all_series = []
        for name, data, color, width in lines:
            series = QLineSeries()
            series.setName(name)
            pen = QPen(color)
            pen.setWidth(width)
            series.setPen(pen)
            if len(data) < 2:
                series.setPointsVisible(True)
            for day, rate in data:
                series.append(QDateTime(day, QTime(0, 0)).toMSecsSinceEpoch(), float(rate))
                values.append(float(rate))
            all_series.append(series)
        zero = QLineSeries()
        zero.setName("0%")
        zero_pen = QPen(QColor("#adb5bd"))
        zero_pen.setStyle(Qt.DashLine)
        zero.setPen(zero_pen)
        for day in (points[0].day, points[-1].day):
            zero.append(QDateTime(day, QTime(0, 0)).toMSecsSinceEpoch(), 0.0)
        for series in [zero, *all_series]:
            chart.addSeries(series)
        chart.legend().markers(zero)[0].setVisible(False)  # 기준선은 범례에서 뺀다

        x_axis = self._history_x_axis(points)
        y_axis = QValueAxis()
        y_axis.setLabelFormat("%.1f")
        y_axis.setTitleText("%")
        padding = (max(values) - min(values)) * 0.1 or 1
        y_axis.setRange(min(values) - padding, max(values) + padding)
        y_axis.applyNiceNumbers()  # 눈금을 0·5·10처럼 읽기 쉬운 값으로(0%가 눈금에 오게)
        chart.addAxis(x_axis, Qt.AlignBottom)
        chart.addAxis(y_axis, Qt.AlignLeft)
        for series in [zero, *all_series]:
            series.attachAxis(x_axis)
            series.attachAxis(y_axis)
        style_axes(chart)

        parts = [f"내 계좌 {fmt.percent(points[-1].return_rate)}"]
        parts += [f"{b.name} {fmt.percent(b.returns[-1][1])}" for b in benchmarks if b.returns]
        if benchmarks:
            note = "  (지수는 ETF 가격 기준, S&P500은 원화 환산)"
        else:
            note = ("  · 시장 지수를 받는 중…" if self._benchmarks_loading
                    else "  · 시장 지수를 받지 못했어요. 잠시 후 다시 시도해요.")
        self.history_label.setText(f"{points[0].day:%Y-%m-%d}부터  |  " + "  ·  ".join(parts) + note)
        self.history_label.setStyleSheet("")

    def _history_x_axis(self, points: list[AssetPoint]) -> QDateTimeAxis:
        x_axis = QDateTimeAxis()
        span = (points[-1].day - points[0].day).days
        x_axis.setFormat("yy/MM/dd" if span > 365 else "MM/dd")  # 1년이 넘으면 연도까지
        first = QDateTime(points[0].day, QTime(0, 0))
        x_axis.setRange(first.addDays(-1), QDateTime(points[-1].day, QTime(0, 0)).addDays(1))
        return x_axis

    def _draw_history_amount(self, points: list[AssetPoint]) -> None:
        chart = self.history_chart
        chart.setTitle("날짜별 총자산")

        total = QLineSeries()
        total.setName("총자산")
        last = points[-1]
        total.setColor(QColor(fmt.color_for(last.return_rate) or "#495057"))
        principal = QLineSeries()
        principal.setName("기초 자금")
        pen = QPen(QColor("#adb5bd"))
        pen.setStyle(Qt.DashLine)
        principal.setPen(pen)
        if len(points) < 2:
            total.setPointsVisible(True)  # 오늘 연 계좌는 점이 하나라 선이 그려지지 않는다
        values = []
        for point in points:
            x = QDateTime(point.day, QTime(0, 0)).toMSecsSinceEpoch()
            # 원 단위는 축 숫자가 너무 길어서 만원 단위로 그린다
            total.append(x, float(point.total) / 10_000)
            principal.append(x, float(point.initial_cash) / 10_000)
            values += [float(point.total) / 10_000, float(point.initial_cash) / 10_000]
        chart.addSeries(principal)
        chart.addSeries(total)

        x_axis = self._history_x_axis(points)
        y_axis = QValueAxis()
        # 변동이 1만원 남짓인 평평한 구간에서는 눈금이 같은 숫자로 찍히지 않게 소수 한 자리까지
        # (라벨 형식 문자열에는 한글을 쓸 수 없어 단위는 축 제목으로)
        y_axis.setLabelFormat("%.1f" if max(values) - min(values) < 10 else "%.0f")
        y_axis.setTitleText("만원")
        padding = (max(values) - min(values)) * 0.1 or max(values) * 0.01 or 1
        y_axis.setRange(min(values) - padding, max(values) + padding)
        chart.addAxis(x_axis, Qt.AlignBottom)
        chart.addAxis(y_axis, Qt.AlignLeft)
        for series in (principal, total):
            series.attachAxis(x_axis)
            series.attachAxis(y_axis)
        style_axes(chart)

        # 최고·최저는 그날 종가로 평가한 날만으로 계산한다(대신 쓴 체결가가 튀는 값을 만들지 않게).
        priced = [p for p in points if not p.missing_price] or points
        best = max(priced, key=lambda p: p.total)
        worst = min(priced, key=lambda p: p.total)
        note = "  · 종가가 없는 날은 마지막 체결가로 계산" if any(p.missing_price for p in points) else ""
        self.history_label.setText(
            f"{points[0].day:%Y-%m-%d} ~ {last.day:%Y-%m-%d}  |  현재 {fmt.won(last.total)} ({fmt.percent(last.return_rate)})"
            f"  |  최고 {fmt.won(best.total)} ({best.day:%m/%d})  ·  최저 {fmt.won(worst.total)} ({worst.day:%m/%d}){note}"
        )
        self.history_label.setStyleSheet(f"color: {fmt.color_for(last.return_rate)};")

    # ------------------------------------------------------------------ 관심 종목
    def load_watchlist(self) -> None:
        if self._watch_loading:  # 직전 갱신이 아직 진행 중이면 또 넣지 않고, 끝난 뒤 한 번 더
            self._watch_reload = True
            return
        self._watch_loading = True

        generation = self._view_generation

        def done(rows: list[WatchRow]) -> None:
            self._watch_loading = False
            if generation != self._view_generation:
                self._load_visible_tab()
                return
            self._show_watchlist(rows)
            if self._watch_reload:
                self._watch_reload = False
                self.load_watchlist()

        def failed(message: str) -> None:
            self._watch_loading = False
            self._watch_reload = False
            self._show_error(message)

        self.reader.run(self.watchlist.rows, done, failed)

    def toggle_watch(self) -> None:
        if not self.current:
            return
        if self._watch_pending:
            return
        symbol = self.current.quote.symbol
        adding = not self.current.watched
        self._watch_pending = True
        self.watch_button.setEnabled(False)

        def job() -> bool:
            if adding:
                self.watchlist.add(symbol)
            else:
                self.watchlist.remove(symbol)
            return adding

        def done(added: bool) -> None:
            self._watch_pending = False
            if self.current and self.current.quote.symbol == symbol:
                self.current.watched = added
                self._show_watch_state()
            self.status.setText(f"{symbol}을(를) 관심 종목에 {'담았습니다' if added else '뺐습니다'}.")
            self.load_watchlist()

        def failed(message: str) -> None:
            self._watch_pending = False
            self._show_watch_state()
            _warn(self, "관심 종목", message)

        self.worker.run(job, done, failed)

    def _remove_selected_watch(self) -> None:
        rows = sorted({index.row() for index in self.watch_table.selectedIndexes()})
        symbols = [self.watch_table.item(row, 1).text() for row in rows]
        if not symbols:
            self.status.setText("뺄 종목을 표에서 선택하세요.")
            return

        def job() -> list[str]:
            for symbol in symbols:
                self.watchlist.remove(symbol)
            return symbols

        def done(removed: list[str]) -> None:
            if self.current and self.current.quote.symbol in removed:
                self.current.watched = False
                self._show_watch_state()
            self.status.setText(f"관심 종목에서 {len(removed)}개를 뺐습니다.")
            self.load_watchlist()

        self.worker.run(job, done, self._show_error)

    def _open_watch(self, row: int, _column: int) -> None:
        self.tabs.setCurrentWidget(self.order_page)
        symbol = self.watch_table.item(row, 1).text()
        self.symbol_input.setText(symbol)
        self.load_quote(symbol)

    def _show_watch_state(self) -> None:
        watched = bool(self.current and self.current.watched)
        self.watch_button.setEnabled(self.current is not None and not self._watch_pending)
        self.watch_button.setChecked(watched)
        self.watch_button.setText("★ 관심" if watched else "☆ 관심")

    def _show_watchlist(self, rows: list[WatchRow]) -> None:
        self.watch_table.setRowCount(len(rows))
        for row, entry in enumerate(rows):
            item, quote = entry.item, entry.quote
            change = quote.change_rate if quote else None
            color = fmt.color_for(change)
            values = [
                _item(item.name),
                _item(item.symbol),
                _item(fmt.price(quote.price, quote.currency) if quote else "시세 없음", align_right=True),
                _item(fmt.percent(change), align_right=True, color=color),
            ]
            for column, cell in enumerate(values):
                self.watch_table.setItem(row, column, cell)

    # ------------------------------------------------------------------ 지정가 주문
    def _is_limit(self) -> bool:
        return self.order_type.currentIndex() == 1

    def _on_order_type_changed(self) -> None:
        self.limit_price.setEnabled(self._is_limit())
        # 지정가는 나중에 체결되므로 메모는 체결 뒤 거래 내역에서 남긴다
        self.note_input.setEnabled(not self._is_limit())
        self.note_input.setPlaceholderText(
            "지정가는 체결 뒤 거래 내역에서 메모를 남겨요" if self._is_limit() else "메모 (선택) — 이 거래를 하는 이유"
        )
        self._update_estimate()
        self._set_order_enabled(True)

    def check_limit_orders(self) -> None:
        if self._orders_checking:
            return
        self._orders_checking = True

        def done(events: list[OrderEvent]) -> None:
            self._orders_checking = False
            self.load_orders()  # "확인 1회" 표시도 바로 보이게
            if events:
                self._notify_order_events(events)
                self.load_portfolio()
                self._load_visible_tab()  # 자산 추이를 보고 있었다면 방금 체결도 그래프에

        def failed(message: str) -> None:
            self._orders_checking = False
            self._show_error(message)

        self.worker.run(self.broker.check_limit_orders, done, failed)

    def _notify_order_events(self, events: list[OrderEvent]) -> None:
        """백그라운드에서 일어난 체결·거부를 놓치지 않게: 막지 않는 알림 창과 탭 제목의 건수."""
        lines = [self._describe_event(e) for e in events]
        if self._order_notice is None:
            self._order_notice = QMessageBox(QMessageBox.Information, "지정가 주문", "", QMessageBox.Ok, self)
            self._order_notice.setTextFormat(Qt.PlainText)
            self._order_notice.setModal(False)
            self._order_notice.finished.connect(lambda _: self._order_notice.setText(""))  # 닫으면 비운다
        previous = self._order_notice.text() if self._order_notice.isVisible() else ""
        # 아직 안 본 앞선 알림은 지우지 않고 이어 붙인다
        self._order_notice.setText("\n".join([previous, *lines]) if previous else "\n".join(lines))
        self._order_notice.show()
        if self.tabs.currentWidget() is not self.orders_tab:
            self._unseen_order_events += len(events)
            self.tabs.setTabText(self.tabs.indexOf(self.orders_tab), f"지정가 주문 ({self._unseen_order_events})")
            self._sync_nav()

    def _clear_order_badge(self) -> None:
        self._unseen_order_events = 0
        self.tabs.setTabText(self.tabs.indexOf(self.orders_tab), "지정가 주문")
        self._sync_nav()

    @staticmethod
    def _describe_event(event: OrderEvent) -> str:
        order, verb = event.order, "매수" if event.order.side is Side.BUY else "매도"
        if event.trade:
            return f"지정가 {verb} 체결: {order.name} {order.quantity:,}주 @ {fmt.price(event.trade.price, order.currency)}"
        return f"지정가 {verb} 거부: {order.name} — {event.note}"

    def load_orders(self) -> None:
        self.worker.run(lambda: self.broker.repo.orders(), self._show_orders, self._show_error)

    def _show_orders(self, orders: list[LimitOrder]) -> None:
        labels = {
            OrderStatus.OPEN: ("대기", ""),
            OrderStatus.FILLED: ("체결", fmt.UP_COLOR),
            OrderStatus.CANCELLED: ("취소", "#868e96"),
            OrderStatus.REJECTED: ("거부", fmt.DOWN_COLOR),
        }
        self.orders_table.setRowCount(len(orders))
        for row, order in enumerate(orders):
            status, color = labels[order.status]
            if order.status is OrderStatus.OPEN and order.armed:
                status = "대기 (확인 1회)"  # 다음 확인에서도 조건이 맞으면 체결
            buy = order.side is Side.BUY
            values = [
                _item(str(order.id), align_right=True),
                _item(order.created_at.strftime("%Y-%m-%d %H:%M")),
                _item("매수" if buy else "매도", color=fmt.UP_COLOR if buy else fmt.DOWN_COLOR),
                _item(f"{order.name} ({order.symbol})"),
                _item(f"{order.quantity:,}", align_right=True),
                _item(fmt.price(order.limit_price, order.currency), align_right=True),
                self._status_item(status, color, order.status),
                _item(order.note),
            ]
            for column, cell in enumerate(values):
                self.orders_table.setItem(row, column, cell)
        self._fit_columns(self.orders_table)

    @staticmethod
    def _status_item(text: str, color: str, status: OrderStatus) -> QTableWidgetItem:
        """보이는 문구와 별개로 실제 상태 값을 담아 둔다(문구를 바꿔도 취소 판단이 흔들리지 않게)."""
        item = _item(text, color=color)
        item.setData(Qt.UserRole, status.value)
        return item

    def _cancel_selected_orders(self) -> None:
        rows = sorted({index.row() for index in self.orders_table.selectedIndexes()})
        if not rows:
            self.status.setText("취소할 주문을 표에서 선택하세요.")
            return
        # 이미 체결·취소·거부된 행은 빼고 대기 중인 주문만 센다(보이는 문구가 아니라 상태 칸에 담아 둔 값으로).
        ids = [int(self.orders_table.item(row, 0).text()) for row in rows
               if self.orders_table.item(row, 6).data(Qt.UserRole) == OrderStatus.OPEN.value]
        if not ids:
            self.status.setText("선택한 주문 중 대기 중인 주문이 없습니다.")
            return
        # Delete 키 하나로 되돌릴 수 없는 취소가 일어나지 않게 확인한다(관심 종목 빼기는 다시 담으면 되니 확인 없음).
        if not _confirm(self, "대기 주문 취소", f"선택한 대기 주문 {len(ids)}건을 취소할까요?"):
            return

        def job() -> int:
            return sum(1 for order_id in ids if self.broker.cancel_order(order_id))

        def done(count: int) -> None:
            self.status.setText(f"대기 주문 {count}건을 취소했습니다." if count else "취소할 수 있는 대기 주문이 없습니다.")
            self.load_orders()

        self.worker.run(job, done, self._show_error)

    def _place_limit_order(self, side: Side) -> None:
        quote = self.current.quote
        quantity = self.quantity.value()
        limit = Decimal(str(round(self.limit_price.value(), self.limit_price.decimals())))
        verb = "매수" if side is Side.BUY else "매도"
        condition = "이하로 내려가면" if side is Side.BUY else "이상으로 오르면"
        amount, fee = self._estimate(side)
        message = (
            f"{quote.name} ({quote.symbol})\n"
            f"현재가 {fmt.price(quote.price, quote.currency)}\n\n"
            f"가격이 {fmt.price(limit, quote.currency)} {condition} {quantity:,}주를 지정가로 {verb}합니다.\n"
            f"예상 금액: {fmt.won(amount)} (수수료·세금 약 {fmt.won(fee)})\n"
            + (f"적용 환율: {self.current.fx_rate:,}원/달러 (주문 기준값으로 저장)\n" if quote.currency is Currency.USD else "")
            + "\n앱이 켜져 있는 동안 1분마다 확인하고, 약 1분 간격으로 두 번 연속 조건이 맞을 때 체결합니다.\n"
            "취소할 때까지 유지되며, 체결할 때 현금이나 보유 수량이 부족하면 거부됩니다."
            + ("\n미국 주식은 체결 때 환율이 주문 때보다 10% 넘게 다르면 체결을 미룹니다." if quote.currency is Currency.USD else "")
        )
        worse = (side is Side.BUY and limit > quote.price) or (side is Side.SELL and limit < quote.price)
        if worse:
            gap = abs(limit - quote.price) / quote.price * 100
            direction = "높은" if side is Side.BUY else "낮은"
            message = (
                f"주의: 지정가가 현재가보다 {gap:.1f}% {direction} 가격이라, 곧 지정가로 {verb}하게 됩니다"
                f"(현재가보다 불리).\n\n" + message
            )
        if not _confirm(self, f"지정가 {verb} 확인", message):
            return
        self._order_pending = True
        self._set_order_enabled(False)

        def done(order: LimitOrder) -> None:
            self._order_pending = False
            self._set_order_enabled(True)
            self.status.setText(f"지정가 {verb} 주문 #{order.id}을(를) 걸어 두었습니다.")
            self.refresh_all()  # 이미 조건이 맞으면 바로 체결된다

        def failed(message: str) -> None:
            self._order_pending = False
            self._set_order_enabled(True)
            _warn(self, f"지정가 {verb} 실패", message)

        expected_price, expected_fx = quote.price, self.current.fx_rate
        self.worker.run(
            lambda: self.broker.place_limit_order(
                side, quote.symbol, quantity, limit, expected_price=expected_price, expected_fx=expected_fx
            ),
            done,
            failed,
        )

    # ------------------------------------------------------------------ 주문
    def place_order(self, side: Side) -> None:
        if not self.current or self._order_pending or self._reset_pending:
            return
        if self._is_limit():
            self._place_limit_order(side)
            return
        quote = self.current.quote
        quantity = self.quantity.value()
        verb = "매수" if side is Side.BUY else "매도"
        amount, fee = self._estimate(side)
        message = (
            f"{quote.name} ({quote.symbol})\n"
            f"{quantity:,}주를 {fmt.price(quote.price, quote.currency)}에 {verb}할까요?\n\n"
            f"예상 금액: {fmt.won(amount)}\n"
            f"예상 수수료·세금: {fmt.won(fee)}\n"
            + (f"적용 환율: {self.current.fx_rate:,}원/달러\n" if quote.currency.value == "USD" else "")
            + f"가격이나 환율이 {PRICE_SLIPPAGE_LIMIT}% 넘게 바뀌면 체결하지 않습니다."
            + (f"\n\n대기 중인 지정가 판매 {self.current.pending_sell:,}주가 있습니다. 지금 팔면 그 주문은 체결 때 거부될 수 있습니다."
               if side is Side.SELL and self.current.pending_sell else "")
        )
        if not _confirm(self, f"{verb} 확인", message):
            return
        self._order_pending = True
        self._set_order_enabled(False)
        action = self.broker.buy if side is Side.BUY else self.broker.sell
        expected_price, expected_fx = quote.price, self.current.fx_rate
        note = self.note_input.text()

        def job() -> tuple[Trade, str]:
            trade = action(quote.symbol, quantity, expected_price=expected_price, expected_fx=expected_fx)
            note_error = ""
            if note.strip():
                try:  # 체결은 이미 끝났다 → 메모 저장이 실패해도 주문 실패로 알리지 않는다
                    self.broker.repo.set_note(trade.id, note)
                except Exception as error:
                    note_error = str(error) if isinstance(error, TradingError) else type(error).__name__
            return trade, note_error

        def done(result: tuple[Trade, str]) -> None:
            trade, note_error = result
            self._order_pending = False
            self.note_input.clear()
            self.status.setText(
                f"{verb} 체결: {trade.name} {trade.quantity:,}주 @ {fmt.price(trade.price, trade.currency)}"
                f" (수수료 {fmt.won(trade.fee_krw)})"
            )
            self.refresh_all()
            if note_error:
                # 상태줄은 곧 시세 갱신으로 덮이므로 따로 알린다. 주문 실패로 읽히지 않게 체결됐다고 먼저 말한다.
                _warn(self, "메모 저장 실패",
                      f"{verb}는 체결됐어요. 메모만 저장하지 못했어요({note_error}).\n"
                      "거래 내역에서 그 거래를 더블클릭해 다시 남길 수 있어요.")

        def failed(message: str) -> None:
            self._order_pending = False
            self._set_order_enabled(True)
            _warn(self, f"{verb} 실패", message)
            self.refresh_all()

        self.worker.run(job, done, failed)

    def _estimate(self, side: Side) -> tuple[Decimal, Decimal]:
        """화면과 확인창에 보여줄 원화 금액과 수수료. 실제 체결과 같은 규칙(broker.fees)으로 계산한다."""
        view = self.current
        price = Decimal(str(self.limit_price.value())) if self._is_limit() else view.quote.price
        amount = krw(price * view.fx_rate * self.quantity.value())
        return amount, self.broker.fees.fee(side, view.quote.currency, amount)

    def _fill_max(self) -> None:
        if not self.current:
            return
        if self.current.max_buy == 0:
            self.status.setText("현금이 부족해 1주도 살 수 없습니다.")
            return
        self.quantity.setValue(self.current.max_buy)

    def _update_estimate(self) -> None:
        if not self.current:
            self.estimate_label.setText("-")
            return
        amount, fee = self._estimate(Side.BUY)
        basis = "지정가 기준, " if self._is_limit() else ""
        self.estimate_label.setText(f"{fmt.won(amount + fee)} ({basis}매수 수수료 포함)")

    def _set_order_enabled(self, enabled: bool) -> None:
        """주문이 진행 중이면 다른 작업 결과가 먼저 도착해도 버튼을 켜지 않는다(중복 주문 방지)."""
        view = self.current
        enabled = enabled and view is not None and not self._order_pending and not self._reset_pending
        # 지정가 매수는 지금 현금으로 살 수 있는지 주문할 때 따로 확인하므로 최대 수량과 무관하게 켠다.
        self.buy_button.setEnabled(enabled and (view.max_buy > 0 or self._is_limit()))
        self.sell_button.setEnabled(enabled and view.held > 0)

    def _open_holding(self, row: int, _column: int) -> None:
        self.tabs.setCurrentWidget(self.order_page)
        symbol = self.holdings_table.item(row, 1).text()
        self.symbol_input.setText(symbol)
        self.load_quote(symbol)

    # ------------------------------------------------------------------ 결과 표시
    def _show_error(self, message: str) -> None:
        self.status.setText(message)
        self._set_order_enabled(True)

    def _show_quote(self, view: _QuoteView) -> None:
        previous = self.current
        if view.period != self._chart_period:
            # 이력을 받지 않은 자동 갱신이거나, 조회가 대기열에 있는 사이 기간을 바꿔서 이전 기간 이력이 왔다.
            # 같은 종목이면 화면에 있는 이력(그 기간 그대로)을 유지하고, 아니면 지금 기간으로 다시 받는다(Mock_QA CR1).
            if previous and previous.quote.symbol == view.quote.symbol:
                view.history, view.period = previous.history, previous.period
            else:
                view.history, view.period = [], None
        self.current = view
        quote = view.quote
        self.name_label.setText(f"{quote.name}  ({quote.symbol})")
        self.price_label.setText(fmt.price(quote.price, quote.currency))
        change = quote.change_rate
        self.change_label.setText(f"전일 대비 {fmt.percent(change)}")
        self.change_label.setStyleSheet(f"color: {fmt.color_for(change)};")
        self.held_label.setText(f"{view.held:,}주 / {view.max_buy:,}주")
        if self._limit_symbol != quote.symbol:  # 같은 종목을 갱신할 때는 사용자가 입력한 지정가를 유지
            self._limit_symbol = quote.symbol
            if quote.currency is Currency.KRW:
                self.limit_price.setDecimals(0)
            else:
                self.limit_price.setDecimals(4 if quote.price < 1 else 2)  # 1달러 미만은 0.00으로 반올림되지 않게
            self.limit_price.setValue(float(quote.price))
        self._update_estimate()
        self._set_order_enabled(True)
        self._show_watch_state()
        self._draw_chart(quote, view.history, view.period)
        self.status.setText(f"{quote.symbol} 시세 갱신 완료 (무료 시세는 최대 약 15분 지연될 수 있습니다)")
        if view.period != self._chart_period:
            self._load_chart()

    def _draw_chart(self, quote: Quote, history: list[PricePoint], period: str | None) -> None:
        """period: 이 이력의 기간. 제목·가로축을 그 기간으로 그린다(지금 고른 기간이 아니라)."""
        _reset_chart(self.chart)
        if not history:
            self.chart.setTitle("")  # 이전 종목 제목이 빈 차트 위에 남지 않게
            return
        series = QLineSeries()
        first, last = history[0].close, history[-1].close
        series.setColor(QColor(fmt.UP_COLOR if last >= first else fmt.DOWN_COLOR))
        for point in history:
            series.append(QDateTime(point.at).toMSecsSinceEpoch(), float(point.close))
        self.chart.addSeries(series)

        x_axis = QDateTimeAxis()
        x_axis.setFormat("yy/MM" if period in ("1y", "5y") else "MM/dd")
        y_axis = QValueAxis()
        y_axis.setLabelFormat("%.0f" if quote.currency.value == "KRW" else "%.2f")
        closes = [float(p.close) for p in history]
        padding = (max(closes) - min(closes)) * 0.05 or 1
        y_axis.setRange(min(closes) - padding, max(closes) + padding)
        self.chart.addAxis(x_axis, Qt.AlignBottom)
        self.chart.addAxis(y_axis, Qt.AlignLeft)
        series.attachAxis(x_axis)
        series.attachAxis(y_axis)
        style_axes(self.chart)
        self.chart.setTitle(html.escape(f"{quote.name} 최근 {self._chart_label(period)} 종가"))  # QChart 제목은 HTML을 해석한다

    def _show_portfolio(self, view: _PortfolioView) -> None:
        summary = view.summary
        self.summary_labels["total"].setText(fmt.won(summary.total))
        self.summary_labels["cash"].setText(fmt.won(summary.cash))
        self.summary_labels["stock"].setText(fmt.won(summary.stock_value))
        rate = summary.total_return_rate
        self.summary_labels["return"].setText(fmt.percent(rate))
        self.summary_labels["return"].setStyleSheet(f"color: {fmt.color_for(rate)};")
        self.summary_labels["realized"].setText(fmt.signed_won(summary.realized_profit))
        self.allocation_panel.set_slices(allocation.slices(view.positions, summary.cash))
        self._show_stats(trade_stats(view.trades))

        self.holdings_table.setRowCount(len(view.positions))
        for row, position in enumerate(sorted(view.positions, key=lambda p: p.value_krw, reverse=True)):
            h, q = position.holding, position.quote
            priced = position.has_price
            color = fmt.color_for(position.profit_krw)
            values = [
                _item(h.name),
                _item(h.symbol),
                _item(f"{h.quantity:,}", align_right=True),
                _item(fmt.won(h.avg_cost_krw), align_right=True),
                _item(fmt.price(q.price, q.currency) if priced else "시세 없음", align_right=True),
                _item(fmt.won(position.value_krw), align_right=True),
                _item(fmt.signed_won(position.profit_krw) if priced else "-", align_right=True, color=color),
                _item(fmt.percent(position.profit_rate) if priced else "-", align_right=True, color=color),
            ]
            for column, item in enumerate(values):
                self.holdings_table.setItem(row, column, item)

        trades = list(reversed(view.trades))
        self.trades_table.setRowCount(len(trades))
        for row, trade in enumerate(trades):
            buy = trade.side is Side.BUY
            values = [
                _item(trade.executed_at.strftime("%Y-%m-%d %H:%M:%S")),
                _item("매수" if buy else "매도", color=fmt.UP_COLOR if buy else fmt.DOWN_COLOR),
                _item(f"{trade.name} ({trade.symbol})"),
                _item(f"{trade.quantity:,}", align_right=True),
                _item(fmt.price(trade.price, trade.currency), align_right=True),
                _item("-" if trade.fx_rate == Decimal(1) else f"{trade.fx_rate:,.2f}", align_right=True),
                _item(fmt.won(trade.amount_krw), align_right=True),
                _item(fmt.won(trade.fee_krw), align_right=True),
                _item(view.notes.get(trade.id, "")),
            ]
            values[0].setData(Qt.UserRole, trade.id)  # 메모를 고칠 때 어느 거래인지
            if note := view.notes.get(trade.id, ""):  # 남는 폭에서 줄어 보이므로 전체는 툴팁(HTML로 해석되지 않게)
                values[8].setToolTip(f"<p style='white-space:pre-wrap'>{html.escape(note)}</p>")
            for column, item in enumerate(values):
                self.trades_table.setItem(row, column, item)
        self._fit_columns(self.trades_table)

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt 이름 규칙)
        self.timer.stop()
        self.worker.wait(CLOSE_WAIT_MS)  # 네트워크가 끊겨도 닫기가 멈추지 않게
        self.reader.wait(CLOSE_WAIT_MS)
        super().closeEvent(event)
