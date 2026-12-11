package com.csm.mobile

import android.util.Log
import net.schmizz.sshj.SSHClient
import net.schmizz.sshj.connection.channel.direct.Parameters
import java.io.Closeable
import java.io.IOException
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.net.Socket

/** A second loopback listener on the already authenticated SSH connection. */
internal class OssPortForwarder(
    private val client: SSHClient,
    localPort: Int,
    remotePort: Int,
) : Closeable {
    private val params = Parameters("127.0.0.1", localPort, "127.0.0.1", remotePort)
    private val socket = TrackedServerSocket().apply {
        try {
            reuseAddress = true
            bind(InetSocketAddress("127.0.0.1", localPort))
        } catch (e: IOException) {
            close()
            throw e
        }
    }
    private val worker = Thread(::listen, "oss-ssh-forwarder").apply {
        isDaemon = true
        start()
    }
    val isListening: Boolean get() = worker.isAlive && !socket.isClosed

    private fun listen() {
        while (!Thread.currentThread().isInterrupted && !socket.isClosed && client.isConnected) {
            try {
                client.newLocalPortForwarder(params, socket).listen()
            } catch (e: IOException) {
                // A refused remote channel does not tear down the SSH session.
                if (!socket.isClosed) Log.d("SshTunnelService", "OSS channel unavailable", e)
            }
            if (!socket.isClosed && client.isConnected) {
                try {
                    Thread.sleep(250)
                } catch (_: InterruptedException) {
                    break
                }
            }
        }
    }

    override fun close() {
        // sshj loops on a closed ServerSocket until its listener thread is
        // interrupted. Interrupt the exact thread before releasing the port.
        worker.interrupt()
        socket.close()
    }

    private class TrackedServerSocket : ServerSocket() {
        private val sockets = mutableSetOf<Socket>()

        override fun accept(): Socket {
            val connection = super.accept()
            synchronized(sockets) {
                if (isClosed) {
                    connection.close()
                    throw IOException("OSS listener closed")
                }
                sockets.removeAll { it.isClosed }
                sockets.add(connection)
            }
            return connection
        }

        override fun close() {
            try {
                super.close()
            } finally {
                synchronized(sockets) {
                    sockets.forEach { runCatching { it.close() } }
                    sockets.clear()
                }
            }
        }
    }
}
