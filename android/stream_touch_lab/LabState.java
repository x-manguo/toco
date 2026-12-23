package dev.autophone.streamtouchlab;

import android.os.Handler;
import android.os.Looper;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.ArrayDeque;
import java.util.Deque;

public final class LabState {
    public static volatile MainActivity activeActivity;

    public static volatile String mode = "radial"; // "radial" | "slider" | "rotate" | "desktop"
    public static volatile String state = "IDLE";
    public static volatile long firstDownTime = -1;
    public static volatile long lastDownTime = -1;
    public static volatile long lastEventTime = -1;
    public static volatile int downCount = 0;
    public static volatile int moveCount = 0;
    public static volatile int upCount = 0;
    public static volatile float fingerX = -1;
    public static volatile float fingerY = -1;

    // Radial mode telemetry
    public static volatile boolean menuOpen = false;
    public static volatile String targetOption = "翻译";
    public static volatile String hoveredOption = "";
    public static volatile String selectedOption = "";
    public static volatile boolean radialHit = false;

    // Slider calibration mode telemetry
    public static volatile String curveType = "quad"; // "quad" | "scurve"
    public static volatile float targetNorm = 0.68f;
    public static volatile float targetX = 0f;
    public static volatile float cursorX = 0f;
    public static volatile float handleX = 0f;
    public static volatile float handleProgress = 0f;
    public static volatile float tolerancePx = 28f;
    public static volatile float errorPx = 9999f;
    public static volatile boolean aligned = false;
    public static volatile boolean lockedAligned = false;

    // Cross-modal rotation calibration telemetry (horizontal drag -> angular rotation!)
    public static volatile boolean rotateInvert = false;
    public static volatile float rotateStartProgress = 0.0f;
    public static volatile float rotateStartAngleDeg = -36f;
    public static volatile float rotateTargetAngleDeg = 0f;
    public static volatile float rotateCurrentAngleDeg = -36f;
    public static volatile float rotateToleranceDeg = 3.5f;
    public static volatile float rotateErrorDeg = 36f;
    public static volatile boolean rotateAligned = false;
    public static volatile boolean rotateLockedAligned = false;

    // Desktop icon drag-and-drop with intermediate trap folders
    public static volatile boolean desktopPickedUp = false;
    public static volatile String desktopTargetFolder = "学习";
    public static volatile String desktopHoveredFolder = "";
    public static volatile String desktopAbsorbedBy = "";
    public static volatile String desktopDroppedIn = "";
    public static volatile boolean desktopHit = false;

    private static final Deque<JSONObject> recentEvents = new ArrayDeque<>();

    public static synchronized void recordEvent(String action, long downTime, long eventTime, float x, float y) {
        if ("DOWN".equals(action)) {
            if (firstDownTime < 0) firstDownTime = downTime;
            downCount++;
        } else if ("MOVE".equals(action)) {
            moveCount++;
        } else if ("UP".equals(action) || "CANCEL".equals(action)) {
            upCount++;
        }
        lastDownTime = downTime;
        lastEventTime = eventTime;
        fingerX = x;
        fingerY = y;
        try {
            JSONObject obj = new JSONObject();
            obj.put("action", action);
            obj.put("down_time", downTime);
            obj.put("event_time", eventTime);
            obj.put("x", Math.round(x));
            obj.put("y", Math.round(y));
            recentEvents.addLast(obj);
            while (recentEvents.size() > 24) {
                recentEvents.removeFirst();
            }
        } catch (Exception ignored) {
        }
    }

    public static synchronized void clearMetrics() {
        state = "IDLE";
        firstDownTime = -1;
        lastDownTime = -1;
        lastEventTime = -1;
        downCount = 0;
        moveCount = 0;
        upCount = 0;
        fingerX = -1;
        fingerY = -1;
        menuOpen = false;
        hoveredOption = "";
        selectedOption = "";
        radialHit = false;
        handleProgress = "rotate".equals(mode) ? rotateStartProgress : 0f;
        aligned = false;
        lockedAligned = false;
        rotateAligned = false;
        rotateLockedAligned = false;
        desktopPickedUp = false;
        desktopHoveredFolder = "";
        desktopAbsorbedBy = "";
        desktopDroppedIn = "";
        desktopHit = false;
        recentEvents.clear();
    }

    public static void resetFromProvider() {
        clearMetrics();
        MainActivity act = activeActivity;
        if (act != null) {
            new Handler(Looper.getMainLooper()).post(act::resetCurrentBench);
        }
    }

    public static synchronized String snapshotJson() {
        try {
            JSONObject root = new JSONObject();
            root.put("mode", mode);
            root.put("state", state);
            root.put("first_down_time", firstDownTime);
            root.put("last_down_time", lastDownTime);
            root.put("same_down_time", firstDownTime >= 0 && firstDownTime == lastDownTime);
            root.put("last_event_time", lastEventTime);
            root.put("down_count", downCount);
            root.put("move_count", moveCount);
            root.put("up_count", upCount);
            root.put("finger_x", Math.round(fingerX));
            root.put("finger_y", Math.round(fingerY));

            JSONObject rad = new JSONObject();
            rad.put("menu_open", menuOpen);
            rad.put("target_option", targetOption);
            rad.put("hovered_option", hoveredOption);
            rad.put("selected_option", selectedOption);
            rad.put("hit", radialHit);
            root.put("radial", rad);

            JSONObject sl = new JSONObject();
            sl.put("curve", curveType);
            sl.put("target_norm", targetNorm);
            sl.put("target_x", Math.round(targetX));
            sl.put("cursor_x", Math.round(cursorX));
            sl.put("handle_x", Math.round(handleX));
            sl.put("handle_progress", Math.round(handleProgress * 1000.0) / 1000.0);
            sl.put("tolerance_px", tolerancePx);
            sl.put("error_px", Math.round(errorPx));
            sl.put("aligned", aligned);
            sl.put("locked_aligned", lockedAligned);
            root.put("slider", sl);

            JSONObject rot = new JSONObject();
            rot.put("curve", curveType);
            rot.put("invert", rotateInvert);
            rot.put("start_progress", rotateStartProgress);
            rot.put("start_angle_deg", rotateStartAngleDeg);
            rot.put("target_angle_deg", rotateTargetAngleDeg);
            rot.put("current_angle_deg", Math.round(rotateCurrentAngleDeg * 100.0) / 100.0);
            rot.put("tolerance_deg", rotateToleranceDeg);
            rot.put("error_deg", Math.round(rotateErrorDeg * 100.0) / 100.0);
            rot.put("aligned", rotateAligned);
            rot.put("locked_aligned", rotateLockedAligned);
            rot.put("handle_progress", Math.round(handleProgress * 1000.0) / 1000.0);
            root.put("rotate", rot);

            JSONObject desk = new JSONObject();
            desk.put("picked_up", desktopPickedUp);
            desk.put("target_folder", desktopTargetFolder);
            desk.put("hovered_folder", desktopHoveredFolder);
            desk.put("absorbed_by", desktopAbsorbedBy);
            desk.put("dropped_in", desktopDroppedIn);
            desk.put("hit", desktopHit);
            root.put("desktop", desk);

            JSONArray arr = new JSONArray();
            for (JSONObject ev : recentEvents) {
                arr.put(ev);
            }
            root.put("recent_events", arr);
            return root.toString();
        } catch (Exception e) {
            return "{\"error\":\"" + e.getMessage() + "\"}";
        }
    }
}
