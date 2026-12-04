mergeInto(LibraryManager.library, {
  // Flush persistentDataPath (IDBFS) to IndexedDB so migrated saves survive a reload.
  RipKitSave_Sync: function () {
    if (typeof FS !== 'undefined' && FS.syncfs) { FS.syncfs(false, function (err) { if (err) console.warn('[RipKit] save sync: ' + err); }); }
  }
});
