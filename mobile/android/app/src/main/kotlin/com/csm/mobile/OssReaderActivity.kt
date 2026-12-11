package com.csm.mobile

import android.annotation.SuppressLint
import android.content.ActivityNotFoundException
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.view.ViewGroup
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.appcompat.app.AppCompatActivity

/** Separate screen on the PGF task, preserving the chat WebView underneath. */
class OssReaderActivity : AppCompatActivity() {
    private var reader: WebView? = null

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val port = intent.getIntExtra(EXTRA_PORT, 0)
        val address = intent.getStringExtra(EXTRA_ADDRESS)
        if (port !in 1..65535 || address.isNullOrBlank()) {
            finish()
            return
        }

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() = finish()
        })
        val view = WebView(this)
        reader = view
        view.settings.apply {
            javaScriptEnabled = true
            allowFileAccess = false
            allowContentAccess = false
        }
        view.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                val uri = request.url
                if (uri.scheme == "http" && uri.host == "127.0.0.1" && uri.port == port) {
                    // The standalone reader's Back link points to its own home
                    // page. Here it closes the reader and resumes the chat.
                    if (request.isForMainFrame && uri.path == "/") {
                        finish()
                        return true
                    }
                    return false
                }
                if (request.hasGesture()) openBrowser(uri)
                return true
            }
        }
        view.setDownloadListener { url, _, _, _, _ -> openBrowser(Uri.parse(url)) }
        setContentView(view)
        view.loadUrl(Uri.Builder()
            .scheme("http")
            .encodedAuthority("127.0.0.1:$port")
            .path("/open")
            .appendQueryParameter("uri", address)
            .build()
            .toString())
    }

    override fun onResume() {
        super.onResume()
        AppForeground.set(true)
    }

    override fun onPause() {
        AppForeground.set(false)
        super.onPause()
    }

    override fun onDestroy() {
        reader?.let { view ->
            (view.parent as? ViewGroup)?.removeView(view)
            view.stopLoading()
            view.destroy()
        }
        reader = null
        super.onDestroy()
    }

    private fun openBrowser(uri: Uri) {
        if (uri.scheme != "http" && uri.scheme != "https") return
        try {
            startActivity(Intent(Intent.ACTION_VIEW, uri))
        } catch (_: ActivityNotFoundException) {
            Toast.makeText(this, R.string.toast_no_browser, Toast.LENGTH_SHORT).show()
        }
    }

    companion object {
        private const val EXTRA_PORT = "oss_reader_port"
        private const val EXTRA_ADDRESS = "oss_reader_address"

        internal fun intent(context: Context, port: Int, address: String): Intent =
            Intent(context, OssReaderActivity::class.java)
                .putExtra(EXTRA_PORT, port)
                .putExtra(EXTRA_ADDRESS, address)
    }
}
