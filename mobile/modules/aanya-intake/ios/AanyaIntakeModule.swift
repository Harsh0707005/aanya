import ExpoModulesCore
import UIKit
import UniformTypeIdentifiers

// Files that arrive by paste or by drag, whatever they are. Two ways in:
//  - readClipboardAsync(): the "Paste" item of the + menu.
//  - IntakeView: wraps the chat. Anything dropped on it, and anything pasted in
//    a text box inside it, comes out as files. Plain words are left to the box.
public class AanyaIntakeModule: Module {
  public func definition() -> ModuleDefinition {
    Name("AanyaIntake")

    AsyncFunction("hasFilesAsync") { () -> Bool in
      UIPasteboard.general.itemProviders.contains(where: Intake.isFile)
    }.runOnQueue(.main)

    AsyncFunction("readClipboardAsync") { (promise: Promise) in
      Intake.load(UIPasteboard.general.itemProviders.filter(Intake.isFile)) { promise.resolve($0) }
    }.runOnQueue(.main)

    View(IntakeView.self) {
      Events("onFiles", "onDragOver")
    }
  }
}

enum Intake {
  // Words and links go into the message as text, unless they are a real file
  // (a .txt or .csv copied in Files carries its file address with it).
  static func fileType(_ p: NSItemProvider) -> String? {
    let types = p.registeredTypeIdentifiers
    let isTexty: (UTType) -> Bool = { $0.conforms(to: .text) || $0.conforms(to: .url) || $0.conforms(to: .rtf) }
    for id in types {
      guard let t = UTType(id), !t.conforms(to: .url) else { continue }
      if (t.conforms(to: .data) || t.conforms(to: .package)) && !isTexty(t) && t.isDeclared { return id }
    }
    if types.contains(UTType.fileURL.identifier) {
      return types.first { id in UTType(id).map { $0.conforms(to: .data) && !$0.conforms(to: .url) } ?? false } ?? UTType.fileURL.identifier
    }
    return nil
  }

  static func isFile(_ p: NSItemProvider) -> Bool { fileType(p) != nil }

  static func load(_ providers: [NSItemProvider], done: @escaping ([[String: Any]]) -> Void) {
    let group = DispatchGroup()
    let lock = NSLock()
    var found: [Int: [String: Any]] = [:]
    for (n, p) in providers.prefix(8).enumerated() {
      guard let id = fileType(p) else { continue }
      group.enter()
      let keep: (URL?) -> Void = { url in
        // The system deletes its copy when this returns, so ours is made here.
        if let url, let file = copy(url, name: p.suggestedName, type: UTType(id)) {
          lock.lock(); found[n] = file; lock.unlock()
        }
        group.leave()
      }
      if id == UTType.fileURL.identifier {
        _ = p.loadObject(ofClass: URL.self) { url, _ in keep(url) }
      } else {
        p.loadFileRepresentation(forTypeIdentifier: id) { url, _ in keep(url) }
      }
    }
    group.notify(queue: .main) { done(found.keys.sorted().compactMap { found[$0] }) }
  }

  private static func copy(_ url: URL, name: String?, type: UTType?) -> [String: Any]? {
    let open = url.startAccessingSecurityScopedResource()
    defer { if open { url.stopAccessingSecurityScopedResource() } }
    var ext = url.pathExtension
    if ext.isEmpty { ext = type?.preferredFilenameExtension ?? "" }
    var base = (name?.isEmpty == false ? name! : url.deletingPathExtension().lastPathComponent)
    base = base.replacingOccurrences(of: "/", with: "-")
    if !ext.isEmpty && (base as NSString).pathExtension.lowercased() != ext.lowercased() { base += "." + ext }
    let dir = FileManager.default.temporaryDirectory.appendingPathComponent("intake-" + UUID().uuidString, isDirectory: true)
    let out = dir.appendingPathComponent(base)
    do {
      try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
      try FileManager.default.copyItem(at: url, to: out)
    } catch { return nil }
    let size = (try? FileManager.default.attributesOfItem(atPath: out.path)[.size] as? Int) ?? nil
    let mime = UTType(filenameExtension: ext)?.preferredMIMEType ?? type?.preferredMIMEType ?? "application/octet-stream"
    return ["uri": out.absoluteString, "name": base, "type": mime, "size": size ?? 0]
  }
}

final class IntakeView: ExpoView, UIDropInteractionDelegate, UITextPasteDelegate {
  let onFiles = EventDispatcher()
  let onDragOver = EventDispatcher()
  private var waiting: [NSItemProvider] = []

  required init(appContext: AppContext? = nil) {
    super.init(appContext: appContext)
    addInteraction(UIDropInteraction(delegate: self))
  }

  // The text box is created by React Native, after this view. It is told that it
  // takes files as well as words, which is what makes iOS offer "Paste" for one.
  override func layoutSubviews() {
    super.layoutSubviews()
    prepare(self)
  }

  private func prepare(_ view: UIView) {
    for child in view.subviews {
      if let box = child as? UITextView, box.pasteDelegate !== self {
        box.pasteDelegate = self
        box.pasteConfiguration = UIPasteConfiguration(acceptableTypeIdentifiers: [
          UTType.text.identifier, UTType.url.identifier, UTType.image.identifier, UTType.movie.identifier,
          UTType.audio.identifier, UTType.pdf.identifier, UTType.fileURL.identifier, UTType.data.identifier, UTType.item.identifier
        ])
      }
      prepare(child)
    }
  }

  func textPasteConfigurationSupporting(_ supporting: UITextPasteConfigurationSupporting, transform item: UITextPasteItem) {
    guard Intake.isFile(item.itemProvider) else { return item.setDefaultResult() }
    item.setNoResult()
    // Several files arrive one call each; they are sent on together.
    waiting.append(item.itemProvider)
    if waiting.count == 1 {
      DispatchQueue.main.async { [weak self] in
        guard let self else { return }
        let all = self.waiting
        self.waiting = []
        self.take(all)
      }
    }
  }

  private func take(_ providers: [NSItemProvider]) {
    onFiles(["files": [], "loading": true])
    Intake.load(providers) { [weak self] files in self?.onFiles(["files": files, "loading": false]) }
  }

  func dropInteraction(_ interaction: UIDropInteraction, canHandle session: UIDropSession) -> Bool {
    session.items.contains { Intake.isFile($0.itemProvider) }
  }

  func dropInteraction(_ interaction: UIDropInteraction, sessionDidEnter session: UIDropSession) { onDragOver(["over": true]) }
  func dropInteraction(_ interaction: UIDropInteraction, sessionDidExit session: UIDropSession) { onDragOver(["over": false]) }
  func dropInteraction(_ interaction: UIDropInteraction, sessionDidEnd session: UIDropSession) { onDragOver(["over": false]) }

  func dropInteraction(_ interaction: UIDropInteraction, sessionDidUpdate session: UIDropSession) -> UIDropProposal {
    UIDropProposal(operation: .copy)
  }

  func dropInteraction(_ interaction: UIDropInteraction, performDrop session: UIDropSession) {
    onDragOver(["over": false])
    take(session.items.map(\.itemProvider).filter(Intake.isFile))
  }
}
