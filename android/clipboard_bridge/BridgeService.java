package dev.autophone.clipboardbridge;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.Service;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Intent;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.os.SystemClock;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;

public class BridgeService extends Service {
    private ServerSocket server;
    private volatile boolean running;
    private final ExecutorService pool = Executors.newFixedThreadPool(4);

    @Override
    public IBinder onBind(Intent i) {
        return null;
    }

    @Override
    public void onCreate() {
        super.onCreate();
        NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        nm.createNotificationChannel(
            new NotificationChannel("lab", "Clipboard lab HTTP", NotificationManager.IMPORTANCE_LOW)
        );
        startForeground(
            1,
            new Notification.Builder(this, "lab")
                .setContentTitle("Clipboard lab bridge running")
                .setContentText("Local HTTP port 8765")
                .setSmallIcon(android.R.drawable.stat_notify_sync)
                .build()
        );
        running = true;
        new Thread(() -> {
            try {
                server = new ServerSocket(8765);
                while (running) {
                    Socket s = server.accept();
                    pool.submit(() -> handle(s));
                }
            } catch (IOException e) {
                if (running) {
                    android.util.Log.e("ClipboardBridge", "server", e);
                }
            }
        }, "clipboard-http").start();
    }

    @Override
    public int onStartCommand(Intent i, int flags, int id) {
        return START_NOT_STICKY;
    }

    @Override
    public void onDestroy() {
        running = false;
        try {
            if (server != null) {
                server.close();
            }
        } catch (Exception ignored) {
        }
        pool.shutdownNow();
        super.onDestroy();
    }

    private static String line(InputStream in) throws IOException {
        ByteArrayOutputStream b = new ByteArrayOutputStream();
        int x;
        while ((x = in.read()) != -1) {
            if (x == 10) break;
            if (x != 13) b.write(x);
            if (b.size() > 8192) throw new IOException("Header too long");
        }
        return b.toString("UTF-8");
    }

    private void reply(Socket s, int code, String type, byte[] body) throws IOException {
        OutputStream o = s.getOutputStream();
        o.write(
            ("HTTP/1.1 " + code + " " + (code == 200 ? "OK" : "Error")
                + "\r\nContent-Type: " + type
                + "\r\nContent-Length: " + body.length
                + "\r\nConnection: close\r\n\r\n").getBytes(StandardCharsets.US_ASCII)
        );
        o.write(body);
        o.flush();
    }

    private void handle(Socket s) {
        try (Socket socket = s) {
            socket.setSoTimeout(8000);
            InputStream in = socket.getInputStream();
            String[] first = line(in).split(" ");
            if (first.length < 2) throw new IOException("Bad request");

            Map<String, String> headers = new HashMap<>();
            String h;
            while (!(h = line(in)).isEmpty()) {
                int n = h.indexOf(':');
                if (n > 0) {
                    headers.put(h.substring(0, n).toLowerCase(Locale.ROOT), h.substring(n + 1).trim());
                }
            }
            String path = first[1];
            if (path.equals("/health")) {
                reply(socket, 200, "application/json", "{\"ok\":true,\"backend\":\"clipboard-bridge-lab\"}".getBytes(StandardCharsets.UTF_8));
                return;
            }
            if (!("Bearer " + BridgeProvider.token(this)).equals(headers.get("authorization"))) {
                reply(socket, 401, "application/json", "{\"error\":\"unauthorized\"}".getBytes(StandardCharsets.UTF_8));
                return;
            }
            int n = Integer.parseInt(headers.getOrDefault("content-length", "0"));
            if (n < 0 || n > 2 * 1024 * 1024) throw new IOException("Body limit 2 MiB");
            byte[] body = new byte[n];
            int p = 0, k;
            while (p < n && (k = in.read(body, p, n - p)) > 0) {
                p += k;
            }
            if (p != n) throw new IOException("Short request body");

            if (path.equals("/clipboard/set") && first[0].equals("POST")) {
                JSONObject req = new JSONObject(new String(body, StandardCharsets.UTF_8));
                String text = req.getString("text");
                String id = req.optString("id", "");
                JSONObject result = new JSONObject();
                CountDownLatch done = new CountDownLatch(1);
                new Handler(Looper.getMainLooper()).post(() -> {
                    try {
                        result.put("id", id);
                        result.put("write_start_ms", SystemClock.elapsedRealtime());
                        ((ClipboardManager) getSystemService(CLIPBOARD_SERVICE))
                            .setPrimaryClip(ClipData.newPlainText("Toco Clipboard Bridge", text));
                        result.put("write_return_ms", SystemClock.elapsedRealtime());
                        result.put("length", text.length());
                        result.put("ok", true);
                    } catch (Exception e) {
                        try {
                            result.put("error", e.toString());
                        } catch (Exception ignored) {
                        }
                    } finally {
                        done.countDown();
                    }
                });
                if (!done.await(5, TimeUnit.SECONDS)) throw new IOException("Main thread timeout");
                reply(socket, 200, "application/json", result.toString().getBytes(StandardCharsets.UTF_8));
            } else if (path.startsWith("/files/") && path.substring(7).matches("[a-zA-Z0-9_.-]{1,80}")) {
                File dir = new File(getFilesDir(), "exchange");
                dir.mkdirs();
                File f = new File(dir, path.substring(7));
                if (first[0].equals("PUT")) {
                    try (FileOutputStream o = new FileOutputStream(f)) {
                        o.write(body);
                    }
                    reply(socket, 200, "application/json", ("{\"ok\":true,\"bytes\":" + body.length + "}").getBytes(StandardCharsets.UTF_8));
                } else if (first[0].equals("GET")) {
                    try (FileInputStream fi = new FileInputStream(f);
                         ByteArrayOutputStream b = new ByteArrayOutputStream()) {
                        byte[] buf = new byte[8192];
                        while ((k = fi.read(buf)) != -1) {
                            b.write(buf, 0, k);
                        }
                        reply(socket, 200, "application/octet-stream", b.toByteArray());
                    }
                } else {
                    reply(socket, 405, "text/plain", new byte[0]);
                }
            } else {
                reply(socket, 404, "text/plain", new byte[0]);
            }
        } catch (Exception e) {
            android.util.Log.w("ClipboardBridge", e.getClass().getSimpleName());
        }
    }
}
