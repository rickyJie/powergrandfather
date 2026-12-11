package com.csm.mobile

import android.annotation.SuppressLint
import android.content.ActivityNotFoundException
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.os.Message
import android.view.MenuItem
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.graphics.drawable.DrawableCompat
import androidx.lifecycle.lifecycleScope
import androidx.webkit.ServiceWorkerControllerCompat
import androidx.webkit.WebViewFeature
import com.csm.mobile.databinding.ActivityWebViewBinding
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONObject
import java.net.Proxy
import java.util.concurrent.TimeUnit

/**
 * Full-screen WebView. Loads `http://localhost:<localPort>/m/{path}`.
 *
 * Deep link: launcher passes `EXTRA_PATH` (e.g. "/missions") — we append
 * it to the base URL. If absent, we load `/m/` (SPA root).
 *
 * Access token: if the saved profile has one, we append `?token=xxx` to
 * the first load only. The mobile SPA's client.ts already knows how to
 * pluck this out of the URL and set the httpOnly cookie on subsequent
 * requests; the token stays out of the URL for later navigation.
 *
 * Tunnel service is NOT owned here — DashboardActivity owns it. This
 * activity just observes state for the top-right pill.
 */
class WebViewActivity : AppCompatActivity() {

    private lateinit var binding: ActivityWebViewBinding
    private var localPort: Int = 8000
    private var deepPath: String = "/"
    private var accessToken: String = ""
    private var firstLoadDone: Boolean = false
    private var ossBase: String? = null
    private var ossLookup: Job? = null
    private val ossLinkScript by lazy { assets.open("oss-links.js").bufferedReader().use { it.readText() } }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        ConfigStore.init(this)
        binding = ActivityWebViewBinding.inflate(layoutInflater)
        setContentView(binding.root)
        setSupportActionBar(binding.toolbar)
        supportActionBar?.setDisplayHomeAsUpEnabled(true)

        val profile = ConfigStore.load() ?: run { finish(); return }
        localPort = profile.localPort
        accessToken = profile.accessToken
        deepPath = savedInstanceState?.getString(STATE_CHAT_PATH)
            ?: intent?.getStringExtra(EXTRA_PATH) ?: "/"

        configureWebView()
        if (ConfigStore.ossEnabled.value) loadOssBase()
        // Pull-to-refresh is DISABLED: the SPA scrolls internally (it is a full
        // 100dvh app whose message list is the scroller, so webview.scrollY stays
        // 0), which made SwipeRefresh fire on every pull-down and STEAL the
        // upward scroll — you couldn't review chat history, and a full reload
        // would drop live WS state anyway. The app stays fresh over its WebSocket;
        // reconnect/relaunch is the manual "reload" path.
        binding.swipe.isEnabled = false
        observeTunnelState()
    }

    override fun onSaveInstanceState(outState: Bundle) {
        // A memory-pressure recreation should also return to the open session.
        val uri = binding.webview.url?.let(Uri::parse)
        val path = uri?.takeIf(::isChatOrigin)?.encodedPath?.removePrefix("/m")
        outState.putString(STATE_CHAT_PATH, path ?: deepPath)
        super.onSaveInstanceState(outState)
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun configureWebView() {
        val wv: WebView = binding.webview
        wv.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            allowFileAccess = false
            allowContentAccess = false
            useWideViewPort = true
            loadWithOverviewMode = true
            cacheMode = WebSettings.LOAD_DEFAULT
            userAgentString = "$userAgentString CSMTunnel/${BuildConfig.VERSION_NAME}"
            // Without these two a WebView refuses to create a second browsing
            // context at all, and it does so SILENTLY — no error, no request,
            // nothing in any log. That is why "Open in browser" and every
            // target="_blank" link in a chat message did nothing on the phone.
            // They only make the attempt reach `onCreateWindow` below, which
            // is where the decision is actually made.
            setSupportMultipleWindows(true)
            javaScriptCanOpenWindowsAutomatically = true
        }
        // Enable service workers so the mobile PWA's Workbox precache registers
        // inside the WebView — without a ServiceWorkerController the SW silently
        // never installs, so the app can't warm-cache the shell or ride out a
        // laggy tunnel offline. http://localhost is a secure context, so SW is
        // permitted. Guarded: a no-op on WebView builds lacking the feature.
        if (WebViewFeature.isFeatureSupported(WebViewFeature.SERVICE_WORKER_BASIC_USAGE)) {
            ServiceWorkerControllerCompat.getInstance().serviceWorkerWebSettings.apply {
                allowContentAccess = false
                allowFileAccess = false
            }
        }
        wv.webViewClient = object : WebViewClient() {
            override fun onPageStarted(view: WebView?, url: String?, favicon: android.graphics.Bitmap?) {
                binding.progressBar.show()
            }
            override fun onPageFinished(view: WebView?, url: String?) {
                binding.progressBar.hide()
                binding.swipe.isRefreshing = false
                firstLoadDone = true
                if (url != null && isChatOrigin(Uri.parse(url))) {
                    installOssLinks()
                    loadOssBase()
                }
            }

            /**
             * Anything that is not the console itself belongs to the phone.
             *
             * An arXiv link in a chat message used to load INSIDE this
             * WebView, replacing the SPA — live socket, transcript, scroll
             * position and all — with a web page, and the only way back was
             * the hardware Back button. The console is the thing this
             * activity hosts; everything else is a visit somewhere.
             */
            override fun shouldOverrideUrlLoading(
                view: WebView,
                request: WebResourceRequest,
            ): Boolean {
                val uri = request.url
                if (request.isForMainFrame && isChatOrigin(uri) && uri.path == OSS_NAVIGATION_PATH) {
                    if (view.url?.let { isChatOrigin(Uri.parse(it)) } == true) {
                        uri.getQueryParameter("uri")?.let(::openOssLink)
                    }
                    return true
                }
                if (isConsole(uri)) return false
                openExternally(uri)
                return true
            }
        }

        /**
         * `window.open` / `target="_blank"`, answered by leaving the app.
         *
         * The URL is not handed to us — it arrives as a navigation on the new
         * window — so the recipe is to give the engine a throwaway WebView,
         * catch its first load, and fire the intent from there. Returning
         * false instead (the default) is what made every one of these vanish
         * without a trace.
         */
        wv.webChromeClient = object : WebChromeClient() {
            override fun onCreateWindow(
                view: WebView,
                isDialog: Boolean,
                isUserGesture: Boolean,
                resultMsg: Message,
            ): Boolean {
                val scratch = WebView(view.context)
                scratch.webViewClient = object : WebViewClient() {
                    override fun shouldOverrideUrlLoading(
                        v: WebView,
                        request: WebResourceRequest,
                    ): Boolean {
                        openExternally(request.url)
                        // Destroying a WebView from inside its own callback
                        // crashes; hand it back to the looper.
                        v.post { v.destroy() }
                        return true
                    }
                }
                (resultMsg.obj as WebView.WebViewTransport).webView = scratch
                resultMsg.sendToTarget()
                return true
            }
        }

        /**
         * Downloads, which Android WebView drops on the floor by default.
         *
         * It has no PDF renderer, so `application/pdf` is classified as a
         * download rather than a navigation — and a WebView with no
         * DownloadListener discards a download SILENTLY. Handing the URL to
         * the system lets whatever the user has installed open it.
         */
        wv.setDownloadListener { url, _, _, _, _ ->
            openExternally(Uri.parse(url))
        }

        wv.postDelayed({ wv.loadUrl(loadUrl(includeToken = accessToken.isNotBlank())) }, 300)
    }

    /** Is this the local console, i.e. the thing this activity exists to show? */
    private fun isConsole(uri: Uri): Boolean {
        val host = uri.host ?: return false
        if (host != "localhost" && host != "127.0.0.1") return false
        return uri.port == localPort || uri.port == -1
    }

    private fun isChatOrigin(uri: Uri): Boolean =
        uri.scheme == "http" && uri.host == "localhost" && uri.port == localPort &&
            (uri.path == "/m" || uri.path?.startsWith("/m/") == true)

    private fun loadOssBase() {
        if (!ConfigStore.ossEnabled.value || ossBase != null || ossLookup?.isActive == true) return
        ossLookup = lifecycleScope.launch {
            ossBase = withContext(Dispatchers.IO) {
                // The existing redirect knows the configured OSS gateway.
                // Read its Location without following it from the phone.
                val probeKey = "__csm_oss_link_probe__"
                val request = Request.Builder()
                    .url("http://localhost:$localPort/api/files/oss-redirect?uri=s3%3A%2F%2F$probeKey")
                    .apply { if (accessToken.isNotBlank()) header("x-csm-token", accessToken) }
                    .build()
                val client = OkHttpClient.Builder()
                    .proxy(Proxy.NO_PROXY)
                    .followRedirects(false)
                    .callTimeout(4, TimeUnit.SECONDS)
                    .build()
                runCatching {
                    client.newCall(request).execute().use { response ->
                        response.header("Location")?.takeIf { response.code == 302 && it.endsWith("/$probeKey") }
                            ?.removeSuffix("/$probeKey")
                            ?.takeIf { Uri.parse(it).scheme in setOf("http", "https") }
                    }
                }.getOrNull()
            }
            if (firstLoadDone) installOssLinks()
        }
    }

    private fun installOssLinks() {
        val view = binding.webview
        if (!ConfigStore.ossEnabled.value || view.url?.let { isChatOrigin(Uri.parse(it)) } != true) return
        val base = JSONObject.quote(ossBase.orEmpty())
        view.evaluateJavascript("$ossLinkScript\nwindow.csmOssLinks($base);", null)
    }

    private fun openOssLink(address: String) {
        if (!ConfigStore.ossEnabled.value) return
        val uri = Uri.parse(address)
        if (uri.scheme != "s3" && !matchesOssBase(uri)) return
        if (TunnelStateBus.ossState.value != OssTunnelStatus.READY) {
            Toast.makeText(this, R.string.toast_oss_unavailable, Toast.LENGTH_SHORT).show()
            return
        }
        val profile = ConfigStore.load() ?: return
        val port = ConfigStore.ossLocalPort(profile)
        startActivity(OssReaderActivity.intent(this, port, address))
    }

    private fun matchesOssBase(uri: Uri): Boolean {
        val base = ossBase?.let(Uri::parse) ?: return false
        val port = if (uri.port != -1) uri.port else if (uri.scheme == "https") 443 else 80
        val basePort = if (base.port != -1) base.port else if (base.scheme == "https") 443 else 80
        return uri.scheme == base.scheme && uri.userInfo == null &&
            !base.host.isNullOrBlank() && uri.host.equals(base.host, ignoreCase = true) && port == basePort &&
            uri.encodedPath?.startsWith(base.encodedPath.orEmpty().trimEnd('/') + "/") == true
    }

    private fun openExternally(uri: Uri) {
        try {
            startActivity(Intent(Intent.ACTION_VIEW, uri).apply {
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            })
        } catch (e: ActivityNotFoundException) {
            // No browser, or a scheme nothing claims. Saying so beats the
            // silence this whole change is about.
            Toast.makeText(this, "没有应用能打开这个链接", Toast.LENGTH_SHORT).show()
        }
    }

    private fun observeTunnelState() {
        TunnelStateBus.state.observe(this) { snap ->
            val (text, bgColor) = when (snap.status) {
                TunnelStatus.CONNECTED -> "已连接" to R.color.status_connected
                TunnelStatus.CONNECTING -> "连接中" to R.color.status_connecting
                TunnelStatus.RECONNECTING -> "重连中" to R.color.status_connecting
                TunnelStatus.ERROR -> "错误" to R.color.status_error
                TunnelStatus.STOPPED -> "已断开" to R.color.status_idle
                TunnelStatus.IDLE -> "空闲" to R.color.status_idle
            }
            binding.statusPill.text = text
            val bg = ContextCompat.getDrawable(this, R.drawable.status_pill_bg)?.mutate()
            if (bg != null) {
                DrawableCompat.setTint(bg, ContextCompat.getColor(this, bgColor))
                binding.statusPill.background = bg
            }
        }
    }

    override fun onOptionsItemSelected(item: MenuItem): Boolean {
        if (item.itemId == android.R.id.home) {
            finish()
            return true
        }
        return super.onOptionsItemSelected(item)
    }

    @Suppress("OVERRIDE_DEPRECATION")
    override fun onBackPressed() {
        if (binding.webview.canGoBack()) {
            binding.webview.goBack()
        } else {
            super.onBackPressed()
        }
    }

    override fun onResume() {
        super.onResume()
        // Screen-on active use of a live session — ask the tunnel for the tight
        // keepalive so a cellular drop recovers in tens of seconds.
        AppForeground.set(true)
    }

    override fun onPause() {
        super.onPause()
        AppForeground.set(false)
    }

    override fun onDestroy() {
        binding.webview.stopLoading()
        binding.webview.destroy()
        super.onDestroy()
    }

    /**
     * A notification tapped while this activity is already alive.
     *
     * `EXTRA_PATH` was read in `onCreate` and nowhere else, so with
     * `FLAG_ACTIVITY_SINGLE_TOP` — which every tray notification uses — the
     * warm tap (the common one; the app is usually still resident) delivered
     * the intent here and the path was dropped on the floor. You landed on
     * whatever session you were last looking at, which on a phone with several
     * live agents is the wrong one.
     */
    override fun onNewIntent(intent: Intent?) {
        super.onNewIntent(intent)
        setIntent(intent)
        val path = intent?.getStringExtra(EXTRA_PATH) ?: return
        deepPath = path
        // Not loaded yet — `configureWebView`'s deferred load will use the
        // field we just set, so navigating here would race it.
        if (!firstLoadDone) return
        navigateInPage(path)
    }

    /**
     * Route the SPA in place instead of reloading it.
     *
     * `loadUrl` would work and is one line, but it tears down the chat
     * WebSocket and replays the transcript from scratch — on a long session
     * that is seconds of spinner for what the user experiences as switching
     * tabs. vue-router's history mode listens for `popstate`, so pushing the
     * URL and dispatching one is a genuine route change with none of that.
     * Falls back to a hard navigation if the page has no history API.
     */
    private fun navigateInPage(path: String) {
        val target = "/m" + if (path.startsWith("/")) path else "/$path"
        val quoted = JSONObject.quote(target)
        val js = """
            (function(p){
              try {
                if (location.pathname === p) return;
                history.pushState({}, '', p);
                window.dispatchEvent(new PopStateEvent('popstate'));
              } catch (e) { location.href = p; }
            })($quoted);
        """.trimIndent()
        binding.webview.evaluateJavascript(js, null)
    }

    private fun loadUrl(includeToken: Boolean): String {
        val path = if (deepPath.startsWith("/")) deepPath else "/$deepPath"
        val base = "http://localhost:$localPort/m$path"
        return if (includeToken && accessToken.isNotBlank()) {
            "$base?token=${Uri.encode(accessToken)}"
        } else base
    }

    companion object {
        const val EXTRA_PATH = "csm_mobile_path"
        private const val STATE_CHAT_PATH = "csm_active_chat_path"
        private const val OSS_NAVIGATION_PATH = "/m/_connector/oss"
    }
}
