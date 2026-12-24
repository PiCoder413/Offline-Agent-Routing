package com.roadtrip.spike

import android.content.Context
import java.io.File
import java.io.FileOutputStream

/**
 * Copies bundled assets into app-private storage on first use. Assets inside
 * the APK are read-only and (for SQLite) not directly openable by path.
 */
object AssetInstaller {

    fun ensureFile(context: Context, assetPath: String, destName: String): File? {
        return try {
            val dest = File(context.filesDir, destName)
            if (dest.exists() && dest.length() > 0) return dest
            val tmp = File(context.filesDir, "$destName.tmp")
            context.assets.open(assetPath).use { input ->
                FileOutputStream(tmp).use { output -> input.copyTo(output) }
            }
            if (dest.exists()) dest.delete()
            if (!tmp.renameTo(dest)) {
                tmp.copyTo(dest, overwrite = true)
                tmp.delete()
            }
            dest
        } catch (e: Exception) {
            null
        }
    }

    fun hasAsset(context: Context, assetPath: String): Boolean {
        return try {
            context.assets.open(assetPath).use { true }
        } catch (e: Exception) {
            false
        }
    }

    /** Recursively copy an asset directory (e.g. model-en-us) into destDir. */
    fun copyAssetDir(context: Context, assetDir: String, destDir: File): Boolean {
        return try {
            if (destDir.exists() && destDir.list()?.isNotEmpty() == true) return true
            destDir.mkdirs()
            val names = context.assets.list(assetDir) ?: return false
            if (names.isEmpty()) return false
            for (name in names) {
                val childAsset = "$assetDir/$name"
                val childDest = File(destDir, name)
                val grandChildren = context.assets.list(childAsset)
                if (grandChildren != null && grandChildren.isNotEmpty()) {
                    copyAssetDir(context, childAsset, childDest)
                } else {
                    context.assets.open(childAsset).use { input ->
                        FileOutputStream(childDest).use { output -> input.copyTo(output) }
                    }
                }
            }
            true
        } catch (e: Exception) {
            false
        }
    }

    /** Ensure the Vosk model dir exists in filesDir; returns null if asset missing. */
    fun ensureVoskModel(context: Context): File? {
        val dest = File(context.filesDir, "model")
        if (File(dest, "conf").exists()) return dest
        if (!hasAsset(context, "model-en-us/uuid") && !hasAsset(context, "model-en-us/conf/mfcc.conf")) {
            // Some zips may not include uuid; try directory listing as a fallback.
            val names = try { context.assets.list("model-en-us") } catch (e: Exception) { null }
            if (names == null || names.isEmpty()) return null
        }
        return if (copyAssetDir(context, "model-en-us", dest)) dest else null
    }
}
