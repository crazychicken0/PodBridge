package com.podbridge.app;

import android.os.Bundle;
import android.widget.ScrollView;
import android.widget.TextView;

import androidx.appcompat.app.AppCompatActivity;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;

public class MainActivity extends AppCompatActivity {
    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        TextView t = new TextView(this);
        t.setPadding(24, 24, 24, 24);
        ScrollView s = new ScrollView(this);
        s.addView(t);
        setContentView(s);
        if (!Python.isStarted()) Python.start(new AndroidPlatform(this));
        try {
            PyObject m = Python.getInstance().getModule("pbselftest");
            t.setText(m.callAttr("run").toString());
        } catch (Throwable e) {
            t.setText("FAILED: " + e);
        }
    }
}
