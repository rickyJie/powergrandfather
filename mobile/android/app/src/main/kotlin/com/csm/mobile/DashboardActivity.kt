package com.csm.mobile

import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings
import android.view.View
import android.view.inputmethod.InputMethodManager
import androidx.activity.OnBackPressedCallback
import androidx.appcompat.app.AppCompatActivity
import android.Manifest
import android.content.pm.PackageManager
import android.os.Build
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import androidx.core.graphics.drawable.DrawableCompat
import com.csm.mobile.databinding.ActivityDashboardBinding
import com.google.android.material.snackbar.Snackbar

/** Launch PGF or manage its connection profile. */
class DashboardActivity : AppCompatActivity() {

    private lateinit var binding: ActivityDashboardBinding

    private var currentStatus: TunnelStatus = TunnelStatus.IDLE
    private var openWhenConnected = false
    private var resumed = false
    private val settingsBack = object : OnBackPressedCallback(false) {
        override fun handleOnBackPressed() {
            showSettings(false)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        ConfigStore.init(this)
        binding = ActivityDashboardBinding.inflate(layoutInflater)
        setContentView(binding.root)

        onBackPressedDispatcher.addCallback(this, settingsBack)
        showSettings(savedInstanceState?.getBoolean("settings_open") == true)
        bindAdvancedToggle()
        bindPrimaryActions()
        bindConfigForm()
        bindOssSwitch()
        bindKeyGen()
        observeTunnelState()
        maybeRequestNotificationPermission()
    }

    override fun onSaveInstanceState(outState: Bundle) {
        outState.putBoolean("settings_open", settingsBack.isEnabled)
        super.onSaveInstanceState(outState)
    }

    private fun showSettings(show: Boolean) {
        if (show) {
            openWhenConnected = false
        } else if (settingsBack.isEnabled) {
            currentFocus?.clearFocus()
            getSystemService(InputMethodManager::class.java)
                ?.hideSoftInputFromWindow(binding.root.windowToken, 0)
        }
        settingsBack.isEnabled = show
        binding.homePanel.visibility = if (show) View.GONE else View.VISIBLE
        binding.settingsPanel.visibility = if (show) View.VISIBLE else View.GONE
        binding.pageTitle.setText(if (show) R.string.title_connection_settings else R.string.title_product)
        binding.btnSettings.setText(if (show) R.string.action_back_home else R.string.action_settings)
        binding.root.scrollTo(0, 0)
    }

    override fun onResume() {
        super.onResume()
        AppForeground.set(true)
        resumed = true
        openIfReady()
    }

    override fun onPause() {
        super.onPause()
        AppForeground.set(false)
        resumed = false
    }

    // ---- primary + secondary actions ----

    private fun bindPrimaryActions() {
        binding.btnConnectOpen.setOnClickListener {
            val profile = ConfigStore.load()
            if (profile == null || !profile.isValid()) {
                showSettings(true)
                return@setOnClickListener
            }
            if (currentStatus == TunnelStatus.CONNECTED) {
                openWebView()
                return@setOnClickListener
            }
            openWhenConnected = true
            currentStatus = TunnelStatus.CONNECTING
            renderStatus(TunnelStateSnapshot(currentStatus))
            startTunnelService()
            maybeRequestBatteryExemption()
        }
        binding.btnSettings.setOnClickListener { showSettings(!settingsBack.isEnabled) }
        binding.btnDisconnect.setOnClickListener {
            openWhenConnected = false
            stopTunnelService()
        }
    }

    private fun bindOssSwitch() {
        binding.switchOss.isSaveEnabled = false
        binding.switchOss.isChecked = ConfigStore.ossEnabled.value
        binding.switchOss.setOnCheckedChangeListener { _, enabled ->
            ConfigStore.setOssEnabled(enabled)
        }
    }

    // ---- config form (inline) ----

    private fun bindConfigForm() {
        ConfigStore.load()?.let { p ->
            binding.editHost.setText(p.host)
            binding.editPort.setText(p.port.toString())
            binding.editUser.setText(p.user)
            binding.editPkey.setText(p.privateKey)
            binding.editPassphrase.setText(p.passphrase)
            binding.editRemotePort.setText(p.remotePort.toString())
            binding.editLocalPort.setText(p.localPort.toString())
            binding.editAccessToken.setText(p.accessToken)
        }
        if (binding.editPort.text.isNullOrBlank()) binding.editPort.setText("22")
        if (binding.editRemotePort.text.isNullOrBlank()) binding.editRemotePort.setText("8000")
        if (binding.editLocalPort.text.isNullOrBlank()) binding.editLocalPort.setText("8000")

        binding.btnSave.setOnClickListener { onSave() }
    }

    // ---- in-app SSH key generation ----

    private fun bindKeyGen() {
        // Show a previously generated public key so the user can re-copy it.
        ConfigStore.loadPublicKey()?.let { showPublicKey(it) }

        binding.btnGenKey.setOnClickListener {
            binding.btnGenKey.isEnabled = false
            Thread {
                val gen = try {
                    KeyGen.generateRsa()
                } catch (t: Throwable) {
                    runOnUiThread {
                        binding.btnGenKey.isEnabled = true
                        Snackbar.make(binding.root, t.message ?: "key gen failed", Snackbar.LENGTH_LONG).show()
                    }
                    return@Thread
                }
                runOnUiThread {
                    binding.editPkey.setText(gen.privatePem)
                    binding.editPassphrase.setText("") // generated key has no passphrase
                    ConfigStore.savePublicKey(gen.publicOpenSsh)
                    showPublicKey(gen.publicOpenSsh)
                    copyToClipboard(gen.publicOpenSsh)
                    binding.btnGenKey.isEnabled = true
                    Snackbar.make(binding.root, R.string.toast_key_generated, Snackbar.LENGTH_LONG).show()
                }
            }.start()
        }

        binding.btnCopyPubkey.setOnClickListener {
            val pub = ConfigStore.loadPublicKey()
            if (pub.isNullOrBlank()) {
                Snackbar.make(binding.root, R.string.toast_no_pubkey, Snackbar.LENGTH_SHORT).show()
            } else {
                copyToClipboard(pub)
                Snackbar.make(binding.root, R.string.toast_pubkey_copied, Snackbar.LENGTH_SHORT).show()
            }
        }
    }

    private fun showPublicKey(pub: String) {
        binding.textPubkeyLabel.visibility = View.VISIBLE
        binding.textPubkey.visibility = View.VISIBLE
        binding.textPubkey.text = pub
    }

    private fun copyToClipboard(text: String) {
        val cm = getSystemService(CLIPBOARD_SERVICE) as android.content.ClipboardManager
        cm.setPrimaryClip(android.content.ClipData.newPlainText("pgf-ssh-pubkey", text))
    }

    private fun onSave() {
        val port = binding.editPort.text.toString().toIntOrNull() ?: 22
        val remotePort = binding.editRemotePort.text.toString().toIntOrNull() ?: 8000
        val localPort = binding.editLocalPort.text.toString().toIntOrNull() ?: remotePort
        val profile = ConfigStore.Profile(
            host = binding.editHost.text.toString().trim(),
            port = port,
            user = binding.editUser.text.toString().trim(),
            privateKey = binding.editPkey.text.toString().trim(),
            passphrase = binding.editPassphrase.text.toString(),
            remotePort = remotePort,
            localPort = localPort,
            accessToken = binding.editAccessToken.text.toString().trim(),
        )
        if (!profile.isValid()) {
            Snackbar.make(binding.root, R.string.toast_config_missing, Snackbar.LENGTH_LONG).show()
            return
        }
        val changed = profile != ConfigStore.load()
        ConfigStore.save(profile)
        showSettings(false)
        Snackbar.make(binding.root, R.string.toast_saved, Snackbar.LENGTH_SHORT).show()
        // Reconnect with the new profile via a plain start: onStartCommand →
        // launchTunnel() already does an ATOMIC teardown+restart (restartMutex +
        // activeForwarder.close() + cancelAndJoin()) on the running instance. The
        // old stop()+postDelayed(start,400) raced a start onto a still-dying
        // instance (stopped=true) → zombie service that leaked resources and
        // never reconnected. Never call shutdown() for a mere profile change.
        if (changed && currentStatus in activeStatuses) {
            currentStatus = TunnelStatus.CONNECTING
            renderStatus(TunnelStateSnapshot(currentStatus))
            startTunnelService()
        } else {
            renderStatus(TunnelStateBus.state.value ?: TunnelStateSnapshot(currentStatus))
        }
    }

    // ---- advanced (collapsed) config ----

    private fun bindAdvancedToggle() {
        binding.advancedSection.visibility = View.GONE
        binding.btnAdvanced.setOnClickListener {
            val show = binding.advancedSection.visibility != View.VISIBLE
            binding.advancedSection.visibility = if (show) View.VISIBLE else View.GONE
            binding.btnAdvanced.setText(
                if (show) R.string.advanced_hide else R.string.advanced_show
            )
        }
    }

    private fun openIfReady() {
        if (resumed && openWhenConnected && currentStatus == TunnelStatus.CONNECTED) {
            openWhenConnected = false
            openWebView()
        }
    }

    private fun openWebView() {
        startActivity(Intent(this, WebViewActivity::class.java))
    }

    // ---- tunnel state ----

    private fun observeTunnelState() {
        TunnelStateBus.state.observe(this) { snap ->
            currentStatus = snap.status
            renderStatus(snap)
            openIfReady()
        }
    }

    private fun renderStatus(snap: TunnelStateSnapshot) {
        binding.statusText.text = when (snap.status) {
            TunnelStatus.IDLE -> getString(R.string.status_idle)
            TunnelStatus.CONNECTING -> getString(R.string.status_connecting)
            TunnelStatus.CONNECTED -> getString(R.string.status_connected)
            TunnelStatus.RECONNECTING -> getString(R.string.status_reconnecting, snap.attempt)
            TunnelStatus.ERROR -> getString(R.string.status_error)
            TunnelStatus.STOPPED -> getString(R.string.status_stopped)
        }
        val bgColor = when (snap.status) {
            TunnelStatus.CONNECTED -> R.color.pgf_status_ok_bg
            TunnelStatus.CONNECTING, TunnelStatus.RECONNECTING -> R.color.pgf_status_warn_bg
            TunnelStatus.ERROR -> R.color.pgf_status_err_bg
            else -> R.color.pgf_status_bg
        }
        val bg = ContextCompat.getDrawable(this, R.drawable.status_background)?.mutate()
        if (bg != null) {
            DrawableCompat.setTint(bg, ContextCompat.getColor(this, bgColor))
            binding.statusText.background = bg
        }
        val connecting = snap.status == TunnelStatus.CONNECTING || snap.status == TunnelStatus.RECONNECTING
        binding.btnConnectOpen.isEnabled = !connecting
        binding.btnConnectOpen.setText(when {
            ConfigStore.load()?.isValid() != true -> R.string.action_setup_connection
            snap.status == TunnelStatus.CONNECTED -> R.string.action_open_web
            snap.status == TunnelStatus.ERROR -> R.string.action_reconnect_open
            else -> R.string.action_connect_open
        })
        binding.btnDisconnect.visibility = if (snap.status in activeStatuses) View.VISIBLE else View.GONE
        binding.statusDetail.text = snap.message
        binding.statusDetail.visibility =
            if (snap.status == TunnelStatus.ERROR && snap.message.isNotBlank()) View.VISIBLE else View.GONE
    }

    // ---- service control ----

    private fun startTunnelService() {
        val intent = Intent(this, SshTunnelService::class.java)
        ContextCompat.startForegroundService(this, intent)
    }

    /**
     * The foreground service + wakelock keep the CPU on, but Doze network
     * deferral and (especially) OEM battery-killers can still freeze/kill the
     * tunnel when the screen is off. A one-time nudge asks the user to grant a
     * battery-optimization exemption; we also point them at the OEM
     * autostart/background whitelist, which no permission can bypass.
     */
    /** Android 13+ requires a runtime grant to post notifications. Ask once on
     *  launch; if denied, the message poller's notify() calls are silently
     *  dropped by the system. */
    private fun maybeRequestNotificationPermission() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) return
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
            == PackageManager.PERMISSION_GRANTED
        ) {
            return
        }
        ActivityCompat.requestPermissions(
            this, arrayOf(Manifest.permission.POST_NOTIFICATIONS), REQ_NOTIF_PERM
        )
    }

    private fun maybeRequestBatteryExemption() {
        val pm = getSystemService(POWER_SERVICE) as PowerManager
        if (pm.isIgnoringBatteryOptimizations(packageName)) return
        if (ConfigStore.batteryPromptShown()) return
        ConfigStore.setBatteryPromptShown(true)
        Snackbar.make(binding.root, R.string.battery_opt_hint, Snackbar.LENGTH_LONG)
            .setAction(R.string.battery_opt_action) {
                val ok = runCatching {
                    startActivity(
                        Intent(
                            Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
                            Uri.parse("package:$packageName"),
                        )
                    )
                }.isSuccess
                if (!ok) {
                    runCatching {
                        startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
                    }
                }
                // Follow-up hint for OEM autostart whitelists.
                Snackbar.make(binding.root, R.string.battery_opt_oem_hint, Snackbar.LENGTH_LONG).show()
            }.show()
    }

    private fun stopTunnelService() {
        val intent = Intent(this, SshTunnelService::class.java).apply {
            action = SshTunnelService.ACTION_STOP
        }
        startService(intent)
    }

    private companion object {
        const val REQ_NOTIF_PERM = 7011
        val activeStatuses = setOf(TunnelStatus.CONNECTED, TunnelStatus.CONNECTING, TunnelStatus.RECONNECTING)
    }
}
