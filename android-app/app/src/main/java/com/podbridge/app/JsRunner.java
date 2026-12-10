package com.podbridge.app;

import android.content.Context;
import android.os.Handler;
import android.os.Looper;
import android.webkit.ValueCallback;
import android.webkit.WebView;

import org.json.JSONArray;

import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

/**
 * Runs JavaScript in a hidden WebView (Chrome's V8) and returns what the script wrote with
 * console.log. yt-dlp needs a JS engine to solve YouTube's signature challenges; Android has none
 * for apps except the WebView, so Python calls this.
 */
public class JsRunner {
    private static Context ctx;
    private static WebView web;
    private static final Handler ui = new Handler(Looper.getMainLooper());

    public static void init(Context c) {
        ctx = c.getApplicationContext();
    }

    /** Blocks the calling (non-UI) thread until the script finishes. */
    public static String run(String js, int timeoutSec) throws Exception {
        final String[] out = new String[1];
        final CountDownLatch done = new CountDownLatch(1);
        final String code = "(function(){var __o=[];var console={log:function(s){__o.push(String(s));}};\n"
                + js + "\n;return __o.join('\\n');})()";
        ui.post(() -> {
            try {
                if (web == null) {
                    web = new WebView(ctx);
                    web.getSettings().setJavaScriptEnabled(true);
                    web.loadDataWithBaseURL("https://localhost/", "<html></html>", "text/html", "utf-8", null);
                }
                web.evaluateJavascript(code, (ValueCallback<String>) v -> {
                    out[0] = v;
                    done.countDown();
                });
            } catch (Throwable t) {
                out[0] = "!" + t;
                done.countDown();
            }
        });
        if (!done.await(timeoutSec, TimeUnit.SECONDS)) throw new Exception("the JavaScript engine timed out");
        String v = out[0];
        if (v == null || v.equals("null")) throw new Exception("the JavaScript engine returned nothing");
        if (v.startsWith("!")) throw new Exception(v.substring(1));
        // evaluateJavascript returns the value JSON-encoded: unwrap the string
        return new JSONArray("[" + v + "]").getString(0);
    }
}
