package com.konit.hankovillage.ui.counter

import android.content.Context
import org.json.JSONObject

/**
 * 강제 종료(Force Stop) 및 네트워크 단절 대비 미전송 단수 로컬 큐
 */
object PendingCounterStorage {
    private const val PREF_NAME = "pending_counter_queue"
    private const val KEY_QUEUE = "queue_json"

    fun savePending(context: Context, projectId: Long, currentRow: Int) {
        val prefs = context.getSharedPreferences(PREF_NAME, Context.MODE_PRIVATE)
        val json = JSONObject(prefs.getString(KEY_QUEUE, "{}") ?: "{}")
        json.put(projectId.toString(), currentRow)
        prefs.edit().putString(KEY_QUEUE, json.toString()).commit()
    }

    fun removePending(context: Context, projectId: Long) {
        val prefs = context.getSharedPreferences(PREF_NAME, Context.MODE_PRIVATE)
        val json = JSONObject(prefs.getString(KEY_QUEUE, "{}") ?: "{}")
        if (json.has(projectId.toString())) {
            json.remove(projectId.toString())
            prefs.edit().putString(KEY_QUEUE, json.toString()).apply()
        }
    }

    fun getAllPending(context: Context): Map<Long, Int> {
        val prefs = context.getSharedPreferences(PREF_NAME, Context.MODE_PRIVATE)
        val json = JSONObject(prefs.getString(KEY_QUEUE, "{}") ?: "{}")
        val result = mutableMapOf<Long, Int>()
        val keys = json.keys()
        while (keys.hasNext()) {
            val key = keys.next()
            key.toLongOrNull()?.let { id ->
                result[id] = json.getInt(key)
            }
        }
        return result
    }

    fun clearAll(context: Context) {
        context.getSharedPreferences(PREF_NAME, Context.MODE_PRIVATE)
            .edit().remove(KEY_QUEUE).apply()
    }
}