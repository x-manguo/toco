package dev.autophone.streamtouchlab;

import android.content.ContentProvider;
import android.content.ContentValues;
import android.database.Cursor;
import android.database.MatrixCursor;
import android.net.Uri;
import android.os.Binder;

public class LabProvider extends ContentProvider {
    @Override
    public boolean onCreate() {
        return true;
    }

    @Override
    public Cursor query(Uri u, String[] p, String s, String[] a, String sort) {
        if (Binder.getCallingUid() != 2000 && Binder.getCallingUid() != android.os.Process.myUid()) {
            throw new SecurityException("ADB shell only");
        }
        String action = u.getLastPathSegment();
        if ("reset".equals(action)) {
            LabState.resetFromProvider();
        }
        MatrixCursor c = new MatrixCursor(new String[]{"json"});
        c.addRow(new Object[]{LabState.snapshotJson()});
        return c;
    }

    @Override
    public String getType(Uri u) {
        return "application/json";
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
