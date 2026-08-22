// Establish the native-messaging connection, then close this tab.
chrome.runtime.sendMessage({ type: "connect" }, () => {
  setTimeout(() => {
    // Closing the tab that opened us keeps chrome://extensions tidy.
    window.close();
    // Some Chrome builds ignore window.close for extension pages opened
    // via tabs.create — fall back to removing this tab explicitly.
    chrome.tabs.getCurrent((tab) => {
      if (tab && tab.id != null) chrome.tabs.remove(tab.id);
    });
  }, 400);
});
