package dev.autophone.clipboardbridge;

import android.content.ContentProvider;
import android.content.ContentValues;
import android.content.Context;
import android.content.SharedPreferences;
import android.database.Cursor;
import android.database.MatrixCursor;
import android.net.Uri;
import android.os.Binder;

import java.util.UUID;

public class BridgeProvider extends ContentProvider {
    @Override
    public boolean onCreate() {
        return true;
    }

    static synchronized String token(Context c) {
        SharedPreferences p = c.getSharedPreferences("local", 0);
        String s = p.getString("token", null);
        if (s == null) {
            s = UUID.randomUUID().toString() + UUID.randomUUID().toString();
            p.edit().putString("token", s).commit();
        }
        return s;
    }

    @Override
    public Cursor query(Uri u, String[] p, String s, String[] a, String sort) {
        if (Binder.getCallingUid() != 2000 && Binder.getCallingUid() != android.os.Process.myUid()) {
            throw new SecurityException("ADB shell only");
        }
        MatrixCursor c = new MatrixCursor(new String[]{"token"});
        c.addRow(new Object[]{token(getContext())});
        return c;
    }

    @Override
    public String getType(Uri u) {
        return "text/plain";
    }

    @Override
    public Uri insert(Uri u, ContentValues v) {
        throw new UnsupportedOperationException();
    }

    @Override
    public int update(Uri u, ContentValues v, String s, String[] a) {
        throw new UnsupportedOperationException();
    }

    @Override
    public int delete(Uri u, String s, String[] a) {
        throw new UnsupportedOperationException();
    }
}
