package app.aanya.intake

import android.content.ClipData
import android.content.ClipDescription
import android.content.ClipboardManager
import android.content.Context
import android.net.Uri
import android.provider.OpenableColumns
import android.view.DragEvent
import android.view.View
import android.view.ViewGroup
import android.webkit.MimeTypeMap
import android.widget.EditText
import androidx.core.view.ContentInfoCompat
import androidx.core.view.OnReceiveContentListener
import androidx.core.view.ViewCompat
import expo.modules.kotlin.AppContext
import expo.modules.kotlin.functions.Coroutine
import expo.modules.kotlin.modules.Module
import expo.modules.kotlin.modules.ModuleDefinition
import expo.modules.kotlin.viewevent.EventDispatcher
import expo.modules.kotlin.views.ExpoView
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import java.io.File
import java.util.UUID
import kotlin.concurrent.thread

// Files that arrive by paste, from the keyboard, or by drag. See the iOS file
// beside this one: the same two ways in, the same events.
class AanyaIntakeModule : Module() {
  private val context: Context get() = requireNotNull(appContext.reactContext)
  private val clip: ClipData? get() = (context.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager).primaryClip

  override fun definition() = ModuleDefinition {
    Name("AanyaIntake")

    AsyncFunction("hasFilesAsync") { Intake.uris(clip).isNotEmpty() }

    AsyncFunction("readClipboardAsync") Coroutine { ->
      val found = Intake.uris(clip)
      withContext(Dispatchers.IO) { found.mapNotNull { Intake.copy(context, it) } }
    }

    View(IntakeView::class) {
      Events("onFiles", "onDragOver")
    }
  }
}

object Intake {
  fun uris(clip: ClipData?): List<Uri> =
    (0 until (clip?.itemCount ?: 0)).mapNotNull { clip?.getItemAt(it)?.uri }.filter { it.scheme == "content" || it.scheme == "file" }.take(8)

  fun copy(context: Context, uri: Uri): Map<String, Any>? = try {
    val type = context.contentResolver.getType(uri) ?: MimeTypeMap.getSingleton().getMimeTypeFromExtension(uri.path?.substringAfterLast('.', "") ?: "") ?: "application/octet-stream"
    var name = context.contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { if (it.moveToFirst()) it.getString(0) else null }
      ?: uri.lastPathSegment ?: "file"
    name = name.substringAfterLast('/')
    if (!name.contains('.')) MimeTypeMap.getSingleton().getExtensionFromMimeType(type)?.let { name += ".$it" }
    val dir = File(context.cacheDir, "intake-" + UUID.randomUUID()).apply { mkdirs() }
    val out = File(dir, name)
    val from = requireNotNull(context.contentResolver.openInputStream(uri))
    from.use { input -> out.outputStream().use { input.copyTo(it) } }
    mapOf<String, Any>("uri" to Uri.fromFile(out).toString(), "name" to name, "type" to type, "size" to out.length().toDouble())
  } catch (_: Exception) {
    null
  }
}

class IntakeView(context: Context, appContext: AppContext) : ExpoView(context, appContext), OnReceiveContentListener {
  private val onFiles by EventDispatcher()
  private val onDragOver by EventDispatcher()
  private val ready = java.util.WeakHashMap<View, Boolean>()

  init {
    // Otherwise anything reaching past its own edge (a menu above the box) is cut off.
    clipChildren = false
    setOnDragListener { _, e -> onDragged(e) }
  }

  // The text box is created by React Native after this view; it is told that it
  // takes files too, which covers paste, the keyboard's pictures, and drops on it.
  //
  // super.onLayout is left out on purpose: this is a LinearLayout underneath, and
  // it would line the children up side by side over the places React Native has
  // already given them. That put the message box off the screen in long chats.
  override fun onLayout(changed: Boolean, l: Int, t: Int, r: Int, b: Int) {
    prepare(this)
  }

  private fun prepare(group: ViewGroup) {
    for (i in 0 until group.childCount) {
      val child = group.getChildAt(i)
      if (child is EditText && ready[child] != true) {
        ready[child] = true
        ViewCompat.setOnReceiveContentListener(child, arrayOf("image/*", "video/*", "audio/*", "application/*", "text/*"), this)
      }
      if (child is ViewGroup) prepare(child)
    }
  }

  override fun onReceiveContent(view: View, payload: ContentInfoCompat): ContentInfoCompat? {
    val split = payload.partition { it.uri != null && it.uri.scheme == "content" }
    val files = split.first
    if (files != null) take(Intake.uris(files.clip), files)
    return split.second        // words are left to the box
  }

  // `hold` keeps the permission to read the file alive until it is copied.
  private fun take(uris: List<Uri>, hold: Any?) {
    if (uris.isEmpty()) return
    onFiles(mapOf("files" to emptyList<Any>(), "loading" to true))
    thread {
      val files = uris.mapNotNull { Intake.copy(context, it) }
      post {
        onFiles(mapOf("files" to files, "loading" to false))
        (hold as? android.view.DragAndDropPermissions)?.release()
      }
    }
  }

  private fun isFile(d: ClipDescription?): Boolean =
    d != null && (0 until d.mimeTypeCount).any { !d.getMimeType(it).startsWith("text/plain") && !d.getMimeType(it).startsWith("text/html") }

  private fun onDragged(e: DragEvent): Boolean {
    when (e.action) {
      DragEvent.ACTION_DRAG_STARTED -> return isFile(e.clipDescription)
      DragEvent.ACTION_DRAG_ENTERED -> onDragOver(mapOf("over" to true))
      DragEvent.ACTION_DRAG_EXITED, DragEvent.ACTION_DRAG_ENDED -> onDragOver(mapOf("over" to false))
      DragEvent.ACTION_DROP -> {
        onDragOver(mapOf("over" to false))
        val allowed = appContext.currentActivity?.requestDragAndDropPermissions(e)
        take(Intake.uris(e.clipData), allowed)
      }
    }
    return true
  }
}
