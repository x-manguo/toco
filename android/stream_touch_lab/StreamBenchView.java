package dev.autophone.streamtouchlab;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.DashPathEffect;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.RectF;
import android.os.Handler;
import android.os.Looper;
import android.view.MotionEvent;
import android.view.View;

import java.util.ArrayList;
import java.util.List;

public class StreamBenchView extends View {
    private static final String[] RADIAL_OPTIONS = {"分享", "收藏", "翻译", "编辑", "置顶", "删除"};
    private static final double[] RADIAL_ANGLES_DEG = {-90, -30, 30, 90, 150, 210};
    private static final long HOLD_DELAY_MS = 450;

    // Realistic compact mobile dimensions on 1080x2400 (~2.625x density)
    private static final float RADIAL_TRIGGER_R = 48f;    // ~36dp icon button
    private static final float RADIAL_RING_R = 168f;      // ~64dp compact orbit
    private static final float RADIAL_BUBBLE_R = 48f;     // ~36dp compact option bubble
    private static final float SLIDER_THUMB_R = 34f;      // ~26dp Material slider thumb
    private static final float SLIDER_TOLERANCE_PX = 14f; // Tight precision tolerance (±14px)

    private final Handler handler = new Handler(Looper.getMainLooper());
    private final Paint pBg = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint pCard = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint pCardInner = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint pStroke = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint pFill = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint pText = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint pSub = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint pDash = new Paint(Paint.ANTI_ALIAS_FLAG);

    private boolean holdingCenter = false;
    private boolean draggingHandle = false;
    private boolean holdingDesktopIcon = false;
    private float dragOffsetX = 0f;
    private final List<float[]> desktopTrail = new ArrayList<>();

    // 4x5 Desktop Launcher folders: {col, row, label, isTarget}
    private static final int[][] DESKTOP_FOLDER_COORDS = {
            {3, 0}, // 学习 (TARGET!)
            {1, 0}, // 影音 (trap)
            {1, 1}, // 社交 (trap)
            {2, 1}, // 购物 (trap)
            {2, 2}, // 游戏 (trap)
            {0, 3}, // 财经 (trap)
            {1, 3}, // 娱乐 (trap)
            {3, 4}, // 新闻 (trap)
    };
    private static final String[] DESKTOP_FOLDER_NAMES = {
            "学习", "影音", "社交", "购物", "游戏", "财经", "娱乐", "新闻"
    };
    private static final int DESKTOP_SRC_COL = 0;
    private static final int DESKTOP_SRC_ROW = 4;

    private final Runnable openMenuTask = () -> {
        if (holdingCenter && "radial".equals(LabState.mode)) {
            LabState.menuOpen = true;
            LabState.state = "MENU_OPEN";
            updateRadialHover(LabState.fingerX, LabState.fingerY);
            invalidate();
        }
    };

    private final Runnable desktopPickupTask = () -> {
        if (holdingDesktopIcon && "desktop".equals(LabState.mode)) {
            LabState.desktopPickedUp = true;
            LabState.state = "PICKED_UP";
            desktopTrail.clear();
            desktopTrail.add(new float[]{LabState.fingerX, LabState.fingerY});
            invalidate();
        }
    };

    public StreamBenchView(Context context) {
        super(context);
        pBg.setColor(Color.rgb(15, 23, 42));
        pCard.setColor(Color.rgb(30, 41, 59));
        pCardInner.setColor(Color.rgb(22, 31, 48));
        pStroke.setStyle(Paint.Style.STROKE);
        pText.setTextAlign(Paint.Align.CENTER);
        pSub.setTextAlign(Paint.Align.LEFT);
        pDash.setStyle(Paint.Style.STROKE);
        pDash.setPathEffect(new DashPathEffect(new float[]{10, 8}, 0));
    }

    public void resetBench() {
        handler.removeCallbacks(openMenuTask);
        handler.removeCallbacks(desktopPickupTask);
        holdingCenter = false;
        draggingHandle = false;
        holdingDesktopIcon = false;
        desktopTrail.clear();
        LabState.clearMetrics();
        LabState.tolerancePx = SLIDER_TOLERANCE_PX;
        float initProg = "rotate".equals(LabState.mode) ? LabState.rotateStartProgress : 0f;
        recomputeSliderCoords(initProg);
        invalidate();
    }

    // Compact horizontal calibration track (~640px wide, centered in a realistic widget card)
    private float railLeft() {
        return getWidth() * 0.20f;
    }

    private float railRight() {
        return getWidth() * 0.80f;
    }

    private float railWidth() {
        return Math.max(1f, railRight() - railLeft());
    }

    private float mapNonLinear(float t) {
        float c = Math.max(0f, Math.min(1f, t));
        if ("scurve".equals(LabState.curveType)) {
            return (float) (0.5 - 0.5 * Math.cos(Math.PI * c));
        }
        return 0.30f * c + 0.70f * c * c;
    }

    private void recomputeSliderCoords(float progress) {
        if (getWidth() <= 0) return;
        float t = Math.max(0f, Math.min(1f, progress));
        LabState.tolerancePx = SLIDER_TOLERANCE_PX;
        LabState.handleProgress = t;
        LabState.handleX = railLeft() + t * railWidth();
        LabState.targetX = railLeft() + LabState.targetNorm * railWidth();
        float mapped = mapNonLinear(t);
        LabState.cursorX = railLeft() + mapped * railWidth();
        LabState.errorPx = Math.abs(LabState.cursorX - LabState.targetX);
        LabState.aligned = LabState.errorPx <= LabState.tolerancePx;

        // Cross-modal rotation mapping (non-linear angle driven by horizontal handle t)
        if (LabState.rotateInvert) {
            // Monotone curve where start t~0.72 gives ~+23 deg; dragging RIGHT increases tilt (+37 deg, worse!),
            // dragging LEFT reduces tilt through 0 deg target to -22 deg.
            LabState.rotateCurrentAngleDeg = -22f + 78f * mapped;
        } else {
            // Starts at -36 deg (t=0); dragging RIGHT rotates clockwise through 0 deg target to +28 deg.
            LabState.rotateCurrentAngleDeg = LabState.rotateStartAngleDeg + 64f * mapped;
        }
        LabState.rotateErrorDeg = Math.abs(LabState.rotateCurrentAngleDeg - LabState.rotateTargetAngleDeg);
        LabState.rotateAligned = LabState.rotateErrorDeg <= LabState.rotateToleranceDeg;
    }

    private float radialCenterX() {
        return getWidth() * 0.50f;
    }

    private float radialCenterY() {
        return getHeight() * 0.50f;
    }

    private void updateRadialHover(float fx, float fy) {
        if (!LabState.menuOpen) {
            LabState.hoveredOption = "";
            return;
        }
        float cx = radialCenterX();
        float cy = radialCenterY();
        float hitR = RADIAL_BUBBLE_R * 1.18f;
        String hit = "";
        for (int i = 0; i < RADIAL_OPTIONS.length; i++) {
            double rad = Math.toRadians(RADIAL_ANGLES_DEG[i]);
            float ox = cx + (float) (Math.cos(rad) * RADIAL_RING_R);
            float oy = cy + (float) (Math.sin(rad) * RADIAL_RING_R);
            if ((float) Math.hypot(fx - ox, fy - oy) <= hitR) {
                hit = RADIAL_OPTIONS[i];
                break;
            }
        }
        LabState.hoveredOption = hit;
        LabState.state = hit.isEmpty() ? "MENU_OPEN" : ("HOVER:" + hit);
    }

    @Override
    protected void onSizeChanged(int w, int h, int oldw, int oldh) {
        super.onSizeChanged(w, h, oldw, oldh);
        recomputeSliderCoords(LabState.handleProgress);
    }

    @Override
    public boolean onTouchEvent(MotionEvent event) {
        float x = event.getX();
        float y = event.getY();
        int act = event.getActionMasked();
        String actName = act == MotionEvent.ACTION_DOWN ? "DOWN"
                : act == MotionEvent.ACTION_MOVE ? "MOVE"
                : act == MotionEvent.ACTION_UP ? "UP"
                : act == MotionEvent.ACTION_CANCEL ? "CANCEL" : "OTHER";
        LabState.recordEvent(actName, event.getDownTime(), event.getEventTime(), x, y);

        if ("radial".equals(LabState.mode)) {
            handleRadialTouch(act, x, y);
        } else if ("desktop".equals(LabState.mode)) {
            handleDesktopTouch(act, x, y);
        } else {
            handleSliderTouch(act, x, y);
        }
        invalidate();
        return true;
    }

    private float desktopCellCenterX(int col) {
        float left = getWidth() * 0.09f;
        float gridW = getWidth() * 0.82f;
        return left + (col + 0.5f) * (gridW / 4f);
    }

    private float desktopCellCenterY(int row) {
        float top = 280f;
        float gridH = Math.max(800f, getHeight() - 520f);
        return top + (row + 0.5f) * (gridH / 5f);
    }

    private void handleDesktopTouch(int act, float x, float y) {
        float sx = desktopCellCenterX(DESKTOP_SRC_COL);
        float sy = desktopCellCenterY(DESKTOP_SRC_ROW);
        if (act == MotionEvent.ACTION_DOWN) {
            handler.removeCallbacks(desktopPickupTask);
            LabState.desktopPickedUp = false;
            LabState.desktopHoveredFolder = "";
            LabState.desktopAbsorbedBy = "";
            LabState.desktopDroppedIn = "";
            LabState.desktopHit = false;
            desktopTrail.clear();
            if (Math.hypot(x - sx, y - sy) <= 95f) {
                holdingDesktopIcon = true;
                LabState.state = "HOLDING_ICON";
                handler.postDelayed(desktopPickupTask, 400);
            } else {
                holdingDesktopIcon = false;
                LabState.state = "MISSED_ICON";
            }
        } else if (act == MotionEvent.ACTION_MOVE) {
            if (!holdingDesktopIcon) return;
            if (!LabState.desktopPickedUp) {
                if (Math.hypot(x - sx, y - sy) > 110f) {
                    handler.removeCallbacks(desktopPickupTask);
                    holdingDesktopIcon = false;
                    LabState.state = "MOVED_BEFORE_PICKUP";
                }
                return;
            }
            if (!LabState.desktopAbsorbedBy.isEmpty()) {
                return; // Already swallowed by an intermediate trap folder!
            }
            desktopTrail.add(new float[]{x, y});
            // Check proximity to all folders
            String hover = "";
            for (int i = 0; i < DESKTOP_FOLDER_COORDS.length; i++) {
                float fx = desktopCellCenterX(DESKTOP_FOLDER_COORDS[i][0]);
                float fy = desktopCellCenterY(DESKTOP_FOLDER_COORDS[i][1]);
                String fname = DESKTOP_FOLDER_NAMES[i];
                double dist = Math.hypot(x - fx, y - fy);
                if (fname.equals(LabState.desktopTargetFolder)) {
                    if (dist <= 95f) {
                        hover = fname;
                    }
                } else {
                    // Intermediate folder suction trap! Passing through center swallows the icon!
                    if (dist <= 82f) {
                        LabState.desktopAbsorbedBy = fname;
                        LabState.desktopHoveredFolder = fname;
                        LabState.desktopDroppedIn = fname;
                        LabState.desktopHit = false;
                        LabState.state = "ABSORBED_BY:" + fname;
                        return;
                    }
                }
            }
            LabState.desktopHoveredFolder = hover;
            LabState.state = hover.isEmpty() ? "DRAGGING_ICON" : ("HOVER_FOLDER:" + hover);
        } else if (act == MotionEvent.ACTION_UP || act == MotionEvent.ACTION_CANCEL) {
            handler.removeCallbacks(desktopPickupTask);
            if (holdingDesktopIcon && LabState.desktopPickedUp && LabState.desktopAbsorbedBy.isEmpty()) {
                if (!LabState.desktopHoveredFolder.isEmpty()) {
                    LabState.desktopDroppedIn = LabState.desktopHoveredFolder;
                    LabState.desktopHit = LabState.desktopDroppedIn.equals(LabState.desktopTargetFolder);
                    LabState.state = "DROPPED_IN:" + LabState.desktopDroppedIn;
                } else {
                    LabState.state = "DROPPED_OUTSIDE";
                }
            } else if (holdingDesktopIcon && !LabState.desktopPickedUp) {
                LabState.state = "EARLY_RELEASE";
            }
            holdingDesktopIcon = false;
            LabState.desktopPickedUp = false;
        }
    }

    private void handleRadialTouch(int act, float x, float y) {
        float cx = radialCenterX();
        float cy = radialCenterY();
        float hitBtnR = RADIAL_TRIGGER_R * 1.25f;
        if (act == MotionEvent.ACTION_DOWN) {
            handler.removeCallbacks(openMenuTask);
            LabState.menuOpen = false;
            LabState.hoveredOption = "";
            LabState.selectedOption = "";
            LabState.radialHit = false;
            if (Math.hypot(x - cx, y - cy) <= hitBtnR) {
                holdingCenter = true;
                LabState.state = "HOLDING";
                handler.postDelayed(openMenuTask, HOLD_DELAY_MS);
            } else {
                holdingCenter = false;
                LabState.state = "MISSED_CENTER";
            }
        } else if (act == MotionEvent.ACTION_MOVE) {
            if (holdingCenter) {
                if (!LabState.menuOpen && Math.hypot(x - cx, y - cy) > hitBtnR * 1.35f) {
                    handler.removeCallbacks(openMenuTask);
                    holdingCenter = false;
                    LabState.state = "MOVED_BEFORE_OPEN";
                } else if (LabState.menuOpen) {
                    updateRadialHover(x, y);
                }
            }
        } else if (act == MotionEvent.ACTION_UP || act == MotionEvent.ACTION_CANCEL) {
            handler.removeCallbacks(openMenuTask);
            if (holdingCenter) {
                if (!LabState.menuOpen) {
                    LabState.state = "EARLY_RELEASE";
                } else {
                    updateRadialHover(x, y);
                    if (!LabState.hoveredOption.isEmpty()) {
                        LabState.selectedOption = LabState.hoveredOption;
                        LabState.radialHit = LabState.selectedOption.equals(LabState.targetOption);
                        LabState.state = "SELECTED:" + LabState.selectedOption;
                    } else {
                        LabState.state = "CANCELLED_OUTSIDE";
                    }
                }
            }
            holdingCenter = false;
            LabState.menuOpen = false;
        }
    }

    private void handleSliderTouch(int act, float x, float y) {
        float handleY = getHeight() * 0.62f;
        boolean isRotate = "rotate".equals(LabState.mode);
        if (act == MotionEvent.ACTION_DOWN) {
            LabState.lockedAligned = false;
            LabState.rotateLockedAligned = false;
            if (Math.hypot(x - LabState.handleX, y - handleY) <= SLIDER_THUMB_R * 1.7f) {
                draggingHandle = true;
                dragOffsetX = x - LabState.handleX;
                LabState.state = "DRAGGING";
            } else {
                draggingHandle = false;
                LabState.state = "MISSED_HANDLE";
            }
        } else if (act == MotionEvent.ACTION_MOVE) {
            if (draggingHandle) {
                float rawX = x - dragOffsetX;
                float prog = (rawX - railLeft()) / railWidth();
                recomputeSliderCoords(prog);
                boolean okNow = isRotate ? LabState.rotateAligned : LabState.aligned;
                LabState.state = okNow ? "ALIGNED_HOLDING" : "DRAGGING";
            }
        } else if (act == MotionEvent.ACTION_UP || act == MotionEvent.ACTION_CANCEL) {
            if (draggingHandle) {
                float rawX = x - dragOffsetX;
                float prog = (rawX - railLeft()) / railWidth();
                recomputeSliderCoords(prog);
                if (isRotate) {
                    LabState.rotateLockedAligned = LabState.rotateAligned;
                    LabState.state = LabState.rotateLockedAligned ? "LOCKED_ALIGNED" : "LOCKED_MISSED";
                } else {
                    LabState.lockedAligned = LabState.aligned;
                    LabState.state = LabState.lockedAligned ? "LOCKED_ALIGNED" : "LOCKED_MISSED";
                }
            }
            draggingHandle = false;
        }
    }

    @Override
    protected void onDraw(Canvas canvas) {
        super.onDraw(canvas);
        int w = getWidth();
        int h = getHeight();
        canvas.drawRect(0, 0, w, h, pBg);

        // Compact header card
        RectF header = new RectF(36, 28, w - 36, 212);
        canvas.drawRoundRect(header, 20, 20, pCard);
        pSub.setColor(Color.rgb(241, 245, 249));
        pSub.setTextSize(36);
        String title = "radial".equals(LabState.mode)
                ? "StreamTouch Lab · 紧凑环形菜单"
                : ("rotate".equals(LabState.mode)
                        ? "StreamTouch Lab · 跨模态旋转校准"
                        : ("desktop".equals(LabState.mode) ? "StreamTouch Lab · 桌面图标绕障拖拽" : "StreamTouch Lab · 紧凑变速校准"));
        canvas.drawText(title, 64, 82, pSub);

        pSub.setTextSize(28);
        pSub.setColor(Color.rgb(56, 189, 248));
        String goalText = "radial".equals(LabState.mode)
                ? "目标：长按卡片中央「+」圆钮，不松手滑向「" + LabState.targetOption + "」后抬起"
                : ("rotate".equals(LabState.mode)
                        ? "目标：水平拖动底部小滑块，将青色旋转水平框校平至绿色水平线"
                        : ("desktop".equals(LabState.mode)
                                ? "目标：长按左下「笔记」绕开途经文件夹，拖入右上「学习」文件夹"
                                : "目标：按住下方蓝色小滑块拖动，使青色游标对齐绿色「目标」刻度"));
        canvas.drawText(goalText, 64, 134, pSub);

        pSub.setTextSize(24);
        boolean okState = ("radial".equals(LabState.mode) && LabState.radialHit)
                || ("slider".equals(LabState.mode) && LabState.lockedAligned)
                || ("rotate".equals(LabState.mode) && LabState.rotateLockedAligned)
                || ("desktop".equals(LabState.mode) && LabState.desktopHit);
        pSub.setColor(okState ? Color.rgb(74, 222, 128) : Color.rgb(250, 204, 21));
        String displayState = (("slider".equals(LabState.mode) || "rotate".equals(LabState.mode)) && "ALIGNED_HOLDING".equals(LabState.state))
                ? "DRAGGING"
                : LabState.state;
        String telemetry = "状态: " + displayState
                + " | down=" + LabState.downCount
                + " move=" + LabState.moveCount
                + " up=" + LabState.upCount;
        canvas.drawText(telemetry, 64, 182, pSub);

        if ("radial".equals(LabState.mode)) {
            drawRadialBench(canvas, w, h);
        } else if ("rotate".equals(LabState.mode)) {
            drawRotateBench(canvas, w, h);
        } else if ("desktop".equals(LabState.mode)) {
            drawDesktopBench(canvas, w, h);
        } else {
            drawSliderBench(canvas, w, h);
        }
    }

    private void drawRadialBench(Canvas canvas, int w, int h) {
        float cx = radialCenterX();
        float cy = radialCenterY();

        // Realistic mock feed card behind the compact radial trigger
        RectF feedCard = new RectF(84, cy - 310, w - 84, cy + 310);
        canvas.drawRoundRect(feedCard, 28, 28, pCard);
        RectF mediaBox = new RectF(116, cy - 270, w - 116, cy + 165);
        canvas.drawRoundRect(mediaBox, 20, 20, pCardInner);
        pSub.setColor(Color.rgb(148, 163, 184));
        pSub.setTextSize(26);
        canvas.drawText("示例消息卡片 · 长按中央操作键呼出快捷环形菜单", 132, cy + 225, pSub);
        pSub.setColor(Color.rgb(100, 116, 139));
        pSub.setTextSize(22);
        canvas.drawText("触发键 96px · 选项气泡 96px · 弹出半径 168px（真实 App 尺寸）", 132, cy + 268, pSub);

        // Subtle orbit guide ring when open
        if (LabState.menuOpen) {
            pDash.setColor(Color.argb(115, 148, 163, 184));
            pDash.setStrokeWidth(3);
            canvas.drawCircle(cx, cy, RADIAL_RING_R, pDash);
        }

        // Compact center trigger button (~36dp)
        pFill.setColor(holdingCenter ? Color.rgb(14, 116, 144) : Color.rgb(2, 132, 199));
        canvas.drawCircle(cx, cy, RADIAL_TRIGGER_R, pFill);
        pStroke.setColor(Color.rgb(125, 211, 252));
        pStroke.setStrokeWidth(4);
        canvas.drawCircle(cx, cy, RADIAL_TRIGGER_R, pStroke);

        pText.setColor(Color.WHITE);
        pText.setTextSize(LabState.menuOpen ? 24 : 44);
        canvas.drawText(LabState.menuOpen ? "拖动" : "+", cx, cy + (LabState.menuOpen ? 9 : 16), pText);

        // Compact 6 radial bubbles (96px diameter, realistic mobile pie menu scale!)
        if (LabState.menuOpen) {
            for (int i = 0; i < RADIAL_OPTIONS.length; i++) {
                String label = RADIAL_OPTIONS[i];
                double rad = Math.toRadians(RADIAL_ANGLES_DEG[i]);
                float ox = cx + (float) (Math.cos(rad) * RADIAL_RING_R);
                float oy = cy + (float) (Math.sin(rad) * RADIAL_RING_R);
                boolean hovered = label.equals(LabState.hoveredOption);

                pFill.setColor(hovered ? Color.rgb(16, 185, 129) : Color.rgb(51, 65, 85));
                canvas.drawCircle(ox, oy, RADIAL_BUBBLE_R, pFill);
                pStroke.setColor(hovered ? Color.rgb(253, 224, 71) : Color.rgb(148, 163, 184));
                pStroke.setStrokeWidth(hovered ? 6 : 3);
                canvas.drawCircle(ox, oy, RADIAL_BUBBLE_R, pStroke);

                pText.setColor(Color.WHITE);
                pText.setTextSize(28);
                canvas.drawText(label, ox, oy + 10, pText);
            }

            if (LabState.fingerX >= 0 && LabState.fingerY >= 0) {
                pStroke.setColor(Color.rgb(250, 204, 21));
                pStroke.setStrokeWidth(4);
                canvas.drawLine(cx, cy, LabState.fingerX, LabState.fingerY, pStroke);
                pFill.setColor(Color.rgb(250, 204, 21));
                canvas.drawCircle(LabState.fingerX, LabState.fingerY, 10, pFill);
            }
        }

        if (!LabState.selectedOption.isEmpty()) {
            RectF card = new RectF(140, h - 220, w - 140, h - 108);
            pFill.setColor(LabState.radialHit ? Color.rgb(6, 78, 59) : Color.rgb(127, 29, 29));
            canvas.drawRoundRect(card, 20, 20, pFill);
            pText.setColor(Color.WHITE);
            pText.setTextSize(34);
            String res = (LabState.radialHit ? "命中目标：" : "选错选项：") + LabState.selectedOption;
            canvas.drawText(res, w * 0.5f, h - 152, pText);
        }
    }

    private void drawSliderBench(Canvas canvas, int w, int h) {
        recomputeSliderCoords(LabState.handleProgress);
        float left = railLeft();
        float right = railRight();
        float stageY = h * 0.44f;
        float handleY = h * 0.62f;

        // Realistic compact photo/parameter calibration card
        RectF panel = new RectF(108, stageY - 175, w - 108, handleY + 115);
        canvas.drawRoundRect(panel, 24, 24, pCard);

        // Upper ruler area inside the compact card
        RectF inner = new RectF(144, stageY - 125, w - 144, stageY + 110);
        canvas.drawRoundRect(inner, 16, 16, pCardInner);

        // Fine ruler track
        pStroke.setColor(Color.rgb(100, 116, 139));
        pStroke.setStrokeWidth(5);
        canvas.drawLine(left, stageY, right, stageY, pStroke);
        pStroke.setStrokeWidth(2);
        for (int i = 0; i <= 20; i++) {
            float tx = left + (right - left) * (i / 20f);
            float tickH = (i % 5 == 0) ? 16 : 8;
            canvas.drawLine(tx, stageY - tickH, tx, stageY + tickH, pStroke);
        }

        // Compact amber distractor reference markers
        float[] distractors = {0.26f, 0.86f};
        String[] dLabels = {"参考A", "参考B"};
        for (int i = 0; i < distractors.length; i++) {
            if (Math.abs(distractors[i] - LabState.targetNorm) < 0.12f) continue;
            float dx = left + distractors[i] * railWidth();
            pFill.setColor(Color.rgb(180, 83, 9));
            canvas.drawCircle(dx, stageY - 40, 11, pFill);
            pStroke.setColor(Color.rgb(217, 119, 6));
            pStroke.setStrokeWidth(3);
            canvas.drawLine(dx, stageY - 28, dx, stageY + 24, pStroke);
            pText.setColor(Color.rgb(251, 191, 36));
            pText.setTextSize(21);
            canvas.drawText(dLabels[i], dx, stageY - 62, pText);
        }

        // Compact green target marker + tight ±14px tolerance band
        float tx = LabState.targetX;
        pFill.setColor(Color.argb(65, 34, 197, 94));
        canvas.drawRect(tx - LabState.tolerancePx, stageY - 38, tx + LabState.tolerancePx, stageY + 38, pFill);
        pStroke.setColor(Color.rgb(34, 197, 94));
        pStroke.setStrokeWidth(4);
        canvas.drawLine(tx, stageY - 52, tx, stageY + 52, pStroke);
        Path diamond = new Path();
        diamond.moveTo(tx, stageY - 72);
        diamond.lineTo(tx + 14, stageY - 56);
        diamond.lineTo(tx, stageY - 40);
        diamond.lineTo(tx - 14, stageY - 56);
        diamond.close();
        pFill.setColor(Color.rgb(34, 197, 94));
        canvas.drawPath(diamond, pFill);
        pText.setColor(Color.rgb(134, 239, 172));
        pText.setTextSize(24);
        canvas.drawText("目标", tx, stageY - 82, pText);

        // Compact movable cyan calibration pointer (zero hint leakage during drag!)
        float cx = LabState.cursorX;
        int ptrColor = Color.rgb(34, 211, 238);
        pStroke.setColor(ptrColor);
        pStroke.setStrokeWidth(4);
        canvas.drawLine(cx, stageY - 26, cx, stageY + 54, pStroke);
        Path tri = new Path();
        tri.moveTo(cx, stageY + 22);
        tri.lineTo(cx - 15, stageY + 54);
        tri.lineTo(cx + 15, stageY + 54);
        tri.close();
        pFill.setColor(ptrColor);
        canvas.drawPath(tri, pFill);
        pText.setColor(ptrColor);
        pText.setTextSize(22);
        canvas.drawText("游标", cx, stageY + 84, pText);

        // Compact status line (only reveals result after UP)
        pText.setTextSize(24);
        if ("LOCKED_ALIGNED".equals(LabState.state)) {
            pText.setColor(Color.rgb(74, 222, 128));
            canvas.drawText("校准成功！最终误差 " + Math.round(LabState.errorPx) + " px（容差 ±" + Math.round(LabState.tolerancePx) + " px）", w * 0.5f, stageY + 146, pText);
        } else if ("LOCKED_MISSED".equals(LabState.state)) {
            pText.setColor(Color.rgb(248, 113, 113));
            canvas.drawText("未对齐：误差 " + Math.round(LabState.errorPx) + " px（容差 ±" + Math.round(LabState.tolerancePx) + " px）", w * 0.5f, stageY + 146, pText);
        } else {
            pText.setColor(Color.rgb(148, 163, 184));
            canvas.drawText("紧凑校准条 · 轨宽 640px · 容差 ±14px · 映射：" + LabState.curveType, w * 0.5f, stageY + 146, pText);
        }

        // Sleek bottom SeekBar-style track & compact 68px thumb
        RectF track = new RectF(left, handleY - 7, right, handleY + 7);
        pFill.setColor(Color.rgb(51, 65, 85));
        canvas.drawRoundRect(track, 7, 7, pFill);
        RectF activeTrack = new RectF(left, handleY - 7, Math.max(left + 10, LabState.handleX), handleY + 7);
        pFill.setColor(Color.rgb(2, 132, 199));
        canvas.drawRoundRect(activeTrack, 7, 7, pFill);

        pFill.setColor(draggingHandle ? Color.rgb(56, 189, 248) : Color.rgb(37, 99, 235));
        canvas.drawCircle(LabState.handleX, handleY, SLIDER_THUMB_R, pFill);
        pStroke.setColor(Color.WHITE);
        pStroke.setStrokeWidth(4);
        canvas.drawCircle(LabState.handleX, handleY, SLIDER_THUMB_R, pStroke);

        // Subtle grip bars inside compact thumb
        pStroke.setColor(Color.argb(200, 255, 255, 255));
        pStroke.setStrokeWidth(3);
        canvas.drawLine(LabState.handleX - 7, handleY - 10, LabState.handleX - 7, handleY + 10, pStroke);
        canvas.drawLine(LabState.handleX + 7, handleY - 10, LabState.handleX + 7, handleY + 10, pStroke);

        pText.setColor(Color.rgb(148, 163, 184));
        pText.setTextSize(22);
        canvas.drawText("按住蓝色小滑块（68px）水平拖动", w * 0.5f, handleY + 74, pText);
    }

    private void drawRotateBench(Canvas canvas, int w, int h) {
        recomputeSliderCoords(LabState.handleProgress);
        float left = railLeft();
        float right = railRight();
        float stageY = h * 0.41f;
        float handleY = h * 0.62f;
        float cx = w * 0.50f;

        // Compact photo-editor leveling card
        RectF panel = new RectF(108, stageY - 235, w - 108, handleY + 115);
        canvas.drawRoundRect(panel, 24, 24, pCard);

        // Inner viewfinder preview box
        RectF inner = new RectF(144, stageY - 195, w - 144, stageY + 150);
        canvas.drawRoundRect(inner, 18, 18, pCardInner);

        // Two subtle amber distractor diagonal angle lines (-22 deg and +22 deg)
        for (float dAng : new float[]{-22f, 22f}) {
            canvas.save();
            canvas.rotate(dAng, cx, stageY - 22);
            pDash.setColor(Color.argb(135, 217, 119, 6));
            pDash.setStrokeWidth(3);
            canvas.drawLine(cx - 245, stageY - 22, cx + 245, stageY - 22, pDash);
            canvas.restore();
        }

        // Fixed emerald-green horizontal 0-deg target level line
        pStroke.setColor(Color.rgb(34, 197, 94));
        pStroke.setStrokeWidth(5);
        canvas.drawLine(170, stageY - 22, w - 170, stageY - 22, pStroke);
        // Small green end ticks & label
        canvas.drawCircle(178, stageY - 22, 8, pFill);
        pFill.setColor(Color.rgb(34, 197, 94));
        canvas.drawCircle(178, stageY - 22, 8, pFill);
        canvas.drawCircle(w - 178, stageY - 22, 8, pFill);
        pText.setColor(Color.rgb(134, 239, 172));
        pText.setTextSize(22);
        canvas.drawText("绿色水平目标线 (0°)", cx, stageY - 156, pText);

        // Rotating electric-cyan photo frame + thick cyan horizon bar
        canvas.save();
        canvas.rotate(LabState.rotateCurrentAngleDeg, cx, stageY - 22);
        RectF photoFrame = new RectF(cx - 210, stageY - 102, cx + 210, stageY + 58);
        pFill.setColor(Color.argb(38, 34, 211, 238));
        canvas.drawRoundRect(photoFrame, 12, 12, pFill);
        pStroke.setColor(Color.rgb(34, 211, 238));
        pStroke.setStrokeWidth(5);
        canvas.drawRoundRect(photoFrame, 12, 12, pStroke);

        // Horizon bar inside the rotating photo frame (must align flat with emerald green line!)
        pStroke.setColor(Color.rgb(56, 189, 248));
        pStroke.setStrokeWidth(7);
        canvas.drawLine(cx - 235, stageY - 22, cx + 235, stageY - 22, pStroke);
        pFill.setColor(Color.rgb(56, 189, 248));
        canvas.drawCircle(cx, stageY - 22, 10, pFill);
        pText.setColor(Color.rgb(186, 230, 253));
        pText.setTextSize(22);
        canvas.drawText("青色画幅水平线", cx, stageY + 34, pText);
        canvas.restore();

        // Status line (zero live degree hint during drag!)
        pText.setTextSize(24);
        if ("LOCKED_ALIGNED".equals(LabState.state)) {
            pText.setColor(Color.rgb(74, 222, 128));
            canvas.drawText(
                    String.format("旋转校准成功！角度误差 %.1f°（容差 ±%.1f°）", LabState.rotateErrorDeg, LabState.rotateToleranceDeg),
                    cx,
                    stageY + 190,
                    pText
            );
        } else if ("LOCKED_MISSED".equals(LabState.state)) {
            pText.setColor(Color.rgb(248, 113, 113));
            canvas.drawText(
                    String.format("未校平：角度误差 %.1f°（容差 ±%.1f°）", LabState.rotateErrorDeg, LabState.rotateToleranceDeg),
                    cx,
                    stageY + 190,
                    pText
            );
        } else {
            pText.setColor(Color.rgb(148, 163, 184));
            canvas.drawText(
                    "跨模态旋转校准 · 容差 ±3.5° · " + (LabState.rotateInvert ? "反向变速" : "正向变速") + " (" + LabState.curveType + ")",
                    cx,
                    stageY + 190,
                    pText
            );
        }

        // Identical compact 640px bottom horizontal track & 68px thumb
        RectF track = new RectF(left, handleY - 7, right, handleY + 7);
        pFill.setColor(Color.rgb(51, 65, 85));
        canvas.drawRoundRect(track, 7, 7, pFill);
        RectF activeTrack = new RectF(left, handleY - 7, Math.max(left + 10, LabState.handleX), handleY + 7);
        pFill.setColor(Color.rgb(2, 132, 199));
        canvas.drawRoundRect(activeTrack, 7, 7, pFill);

        pFill.setColor(draggingHandle ? Color.rgb(56, 189, 248) : Color.rgb(37, 99, 235));
        canvas.drawCircle(LabState.handleX, handleY, SLIDER_THUMB_R, pFill);
        pStroke.setColor(Color.WHITE);
        pStroke.setStrokeWidth(4);
        canvas.drawCircle(LabState.handleX, handleY, SLIDER_THUMB_R, pStroke);

        pStroke.setColor(Color.argb(200, 255, 255, 255));
        pStroke.setStrokeWidth(3);
        canvas.drawLine(LabState.handleX - 7, handleY - 10, LabState.handleX - 7, handleY + 10, pStroke);
        canvas.drawLine(LabState.handleX + 7, handleY - 10, LabState.handleX + 7, handleY + 10, pStroke);

        pText.setColor(Color.rgb(148, 163, 184));
        pText.setTextSize(22);
        canvas.drawText("横向拖动蓝色小滑块（68px）控制上方画幅旋转", cx, handleY + 74, pText);
    }

    private void drawDesktopBench(Canvas canvas, int w, int h) {
        // Subtle 4x5 launcher grid background slots
        for (int r = 0; r < 5; r++) {
            for (int c = 0; c < 4; c++) {
                float cx = desktopCellCenterX(c);
                float cy = desktopCellCenterY(r);
                pStroke.setColor(Color.argb(40, 148, 163, 184));
                pStroke.setStrokeWidth(2);
                canvas.drawRoundRect(new RectF(cx - 66, cy - 66, cx + 66, cy + 66), 24, 24, pStroke);
            }
        }

        // Draw breadcrumb drag trail so MP4 clearly shows the multi-turn obstacle-avoiding route!
        if (desktopTrail.size() >= 2) {
            Path path = new Path();
            path.moveTo(desktopTrail.get(0)[0], desktopTrail.get(0)[1]);
            for (int i = 1; i < desktopTrail.size(); i++) {
                path.lineTo(desktopTrail.get(i)[0], desktopTrail.get(i)[1]);
            }
            pStroke.setColor(LabState.desktopAbsorbedBy.isEmpty()
                    ? Color.argb(210, 250, 204, 21)
                    : Color.argb(220, 248, 113, 113));
            pStroke.setStrokeWidth(7);
            canvas.drawPath(path, pStroke);
        }

        // Draw folders (target folder + 7 intermediate trap folders)
        for (int i = 0; i < DESKTOP_FOLDER_COORDS.length; i++) {
            float fx = desktopCellCenterX(DESKTOP_FOLDER_COORDS[i][0]);
            float fy = desktopCellCenterY(DESKTOP_FOLDER_COORDS[i][1]);
            String fname = DESKTOP_FOLDER_NAMES[i];
            boolean isTarget = fname.equals(LabState.desktopTargetFolder);
            boolean isHovered = fname.equals(LabState.desktopHoveredFolder);
            boolean isAbsorber = fname.equals(LabState.desktopAbsorbedBy);

            float half = (isHovered || isAbsorber) ? 78f : 66f;
            RectF box = new RectF(fx - half, fy - half, fx + half, fy + half);

            if (isAbsorber) {
                pFill.setColor(Color.rgb(153, 27, 27));
                pStroke.setColor(Color.rgb(248, 113, 113));
                pStroke.setStrokeWidth(6);
            } else if (isTarget && isHovered) {
                pFill.setColor(Color.rgb(6, 95, 70));
                pStroke.setColor(Color.rgb(74, 222, 128));
                pStroke.setStrokeWidth(7);
            } else if (isTarget) {
                pFill.setColor(Color.rgb(20, 56, 54));
                pStroke.setColor(Color.rgb(34, 197, 94));
                pStroke.setStrokeWidth(5);
            } else {
                pFill.setColor(Color.rgb(38, 49, 68));
                pStroke.setColor(Color.rgb(100, 116, 139));
                pStroke.setStrokeWidth(3);
            }
            canvas.drawRoundRect(box, 26, 26, pFill);
            canvas.drawRoundRect(box, 26, 26, pStroke);

            // 2x2 miniature folder app squares inside folder icon
            float mini = 20f;
            float gap = 12f;
            int miniCol = isTarget ? Color.rgb(110, 231, 183) : Color.rgb(148, 163, 184);
            pFill.setColor(miniCol);
            for (int mr = 0; mr < 2; mr++) {
                for (int mc = 0; mc < 2; mc++) {
                    float mx = fx + (mc == 0 ? -(mini + gap / 2f) : (gap / 2f));
                    float my = fy + (mr == 0 ? -(mini + gap / 2f) : (gap / 2f));
                    canvas.drawRoundRect(new RectF(mx, my, mx + mini, my + mini), 6, 6, pFill);
                }
            }

            pText.setColor(isTarget ? Color.rgb(134, 239, 172) : Color.rgb(226, 232, 240));
            pText.setTextSize(26);
            canvas.drawText(fname, fx, fy + half + 32, pText);
        }

        // Source app icon 「笔记」 (at home slot before pickup, or floating under finger while picked up!)
        boolean droppedDone = !LabState.desktopDroppedIn.isEmpty();
        if (!droppedDone) {
            float ix = LabState.desktopPickedUp ? LabState.fingerX : desktopCellCenterX(DESKTOP_SRC_COL);
            float iy = LabState.desktopPickedUp ? LabState.fingerY : desktopCellCenterY(DESKTOP_SRC_ROW);
            float r = LabState.desktopPickedUp ? 64f : 56f;
            RectF iconBox = new RectF(ix - r, iy - r, ix + r, iy + r);
            pFill.setColor(LabState.desktopPickedUp ? Color.rgb(14, 165, 233) : Color.rgb(37, 99, 235));
            canvas.drawRoundRect(iconBox, 26, 26, pFill);
            pStroke.setColor(LabState.desktopPickedUp ? Color.rgb(253, 224, 71) : Color.rgb(147, 197, 253));
            pStroke.setStrokeWidth(LabState.desktopPickedUp ? 6 : 4);
            canvas.drawRoundRect(iconBox, 26, 26, pStroke);

            pText.setColor(Color.WHITE);
            pText.setTextSize(32);
            canvas.drawText("笔记", ix, iy + 12, pText);
            if (!LabState.desktopPickedUp) {
                pText.setColor(Color.rgb(186, 230, 253));
                pText.setTextSize(24);
                canvas.drawText("长按拖动", ix, iy + r + 30, pText);
            }
        }

        // Result banner at bottom
        if (!LabState.desktopAbsorbedBy.isEmpty()) {
            RectF card = new RectF(90, h - 205, w - 90, h - 98);
            pFill.setColor(Color.rgb(127, 29, 29));
            canvas.drawRoundRect(card, 20, 20, pFill);
            pText.setColor(Color.WHITE);
            pText.setTextSize(32);
            canvas.drawText("途经碰撞：被「" + LabState.desktopAbsorbedBy + "」文件夹误吸附！", w * 0.5f, h - 140, pText);
        } else if (LabState.desktopHit) {
            RectF card = new RectF(90, h - 205, w - 90, h - 98);
            pFill.setColor(Color.rgb(6, 78, 59));
            canvas.drawRoundRect(card, 20, 20, pFill);
            pText.setColor(Color.WHITE);
            pText.setTextSize(32);
            canvas.drawText("绕障成功！已安全放入「" + LabState.desktopDroppedIn + "」文件夹", w * 0.5f, h - 140, pText);
        } else if (!LabState.desktopDroppedIn.isEmpty() || "DROPPED_OUTSIDE".equals(LabState.state)) {
            RectF card = new RectF(90, h - 205, w - 90, h - 98);
            pFill.setColor(Color.rgb(120, 53, 15));
            canvas.drawRoundRect(card, 20, 20, pFill);
            pText.setColor(Color.WHITE);
            pText.setTextSize(30);
            canvas.drawText("未落入目标文件夹（" + LabState.state + "）", w * 0.5f, h - 140, pText);
        }
    }
}
