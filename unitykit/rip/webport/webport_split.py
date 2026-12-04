# Splits big files of a Unity WebGL build into .partNNNN pieces and installs the joiner (sw.js) into index.html.
# usage: python webport_split.py <build folder> <folder holding sw.js + loader-snippet.js> <folder to move originals to>
#
# Running it twice is safe: files that are already split are skipped, and any .partNNNN group the manifest
# does not know about is recovered from the parts on disk. The joiner (sw.js) serves the original name by
# streaming the parts back together, so a manifest that has lost an entry - or an entire lost
# split-files.json - makes that file 404 in the browser. The first build here shipped without its manifest
# for exactly that reason.
import glob, json, os, re, shutil, sys
PART = int(float(os.environ.get('WEBPORT_PART_MB', '19')) * 1024 * 1024)  # RipKit: size set from the GUI
PART_RE = re.compile(r'^(?P<base>.+)\.part(?P<n>\d{4})$')
build, files_dir, originals = sys.argv[1], sys.argv[2], sys.argv[3]
manifest_path = os.path.join(build, 'split-files.json')
manifest = json.load(open(manifest_path)) if os.path.exists(manifest_path) else {}


def part_type(rel):
    return 'application/wasm' if rel.endswith('.wasm') else 'application/octet-stream'


def scan_parts():
    """original relative path -> {parts, size} for every .partNNNN group already in the build folder."""
    found = {}
    for root, dirs, names in os.walk(build):
        for name in names:
            match = PART_RE.match(name)
            if not match:
                continue
            rel = os.path.relpath(os.path.join(root, match.group('base')), build).replace(os.sep, '/')
            entry = found.setdefault(rel, {'parts': 0, 'size': 0})
            entry['parts'] = max(entry['parts'], int(match.group('n')))
            entry['size'] += os.path.getsize(os.path.join(root, name))
    return found


for root, dirs, names in os.walk(build):
    for name in names:
        path = os.path.join(root, name)
        rel = os.path.relpath(path, build).replace(os.sep, '/')
        size = os.path.getsize(path)
        if '.part' in name[-9:] or size <= PART:
            continue
        count = 0
        with open(path, 'rb') as src:
            while True:
                chunk = src.read(PART)
                if not chunk:
                    break
                count += 1
                with open('%s.part%04d' % (path, count), 'wb') as dst:
                    dst.write(chunk)
        manifest[rel] = {'parts': count, 'size': size, 'type': part_type(rel)}
        dest = os.path.join(originals, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.move(path, dest)
        print('split %s (%d bytes) into %d parts' % (rel, size, count))

recovered = {rel: info for rel, info in scan_parts().items() if rel not in manifest}
for rel, info in recovered.items():
    info['type'] = part_type(rel)
    manifest[rel] = info
if recovered:
    print('recovered %d manifest entr%s from parts already on disk' % (len(recovered), 'y' if len(recovered) == 1 else 'ies'))

json.dump(manifest, open(manifest_path, 'w'), indent=2)
shutil.copyfile(os.path.join(files_dir, 'sw.js'), os.path.join(build, 'sw.js'))

# ---------------------------------------------------------------------------------------------
# StreamingAssets on WebGL are served over HTTP, so Application.streamingAssetsPath is an http URL
# and every File.ReadAllText / Directory.GetFiles call under it fails with
#   Could not find a part of the path "/http:/host/StreamingAssets/..."
# The game reads its JSON data files (caller identities, gameplay prompts, gambling catalog, speech
# languages) synchronously while it initialises, so the page downloads them before main() runs and
# writes them into the WebGL file system at the path the game computes from that URL.
# The list is generated here, after the build, so a rebuild cannot leave it stale.
MIRROR_SOURCE = 'streaming-assets.js'
MIRROR_SCRIPT = 'webport-streaming.js'
MIRROR_INDEX = os.path.join(build, 'StreamingAssets', 'port-fs-index.json')
MIRROR_EXTS = ('.json', '.txt', '.csv', '.md', '.bytes', '.ttf')
MIRROR_SKIP = ('aa/',)  # Addressables bundles are fetched by Addressables, never by File IO


def write_streaming_index():
    root = os.path.join(build, 'StreamingAssets')
    files = []
    for dirpath, dirnames, names in os.walk(root):
        for name in names:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace(os.sep, '/')
            if not rel.lower().endswith(MIRROR_EXTS) or rel.startswith(MIRROR_SKIP):
                continue
            files.append({'path': rel, 'size': os.path.getsize(full)})
    files.sort(key=lambda item: item['path'])
    with open(MIRROR_INDEX, 'w', newline='\n') as out:
        json.dump({'files': files}, out, indent=0)
    total = sum(item['size'] for item in files)
    print('StreamingAssets index: %d files, %.1f MB' % (len(files), total / 1048576.0))


def patch_loader_prerun():
    """Start the StreamingAssets mirror from the loader's preRun, before Unity's main()."""
    patched = 0
    for path in glob.glob(os.path.join(build, 'Build', '*.loader.js')):
        text = open(path, encoding='utf-8').read()
        if 'webPortMirrorStreamingAssets' in text:
            continue
        if text.count('preRun:[],postRun:[]') != 1:
            raise SystemExit('%s: could not find the preRun hook - Unity changed its loader' % path)
        text = text.replace(
            'preRun:[],postRun:[]',
            'preRun:[function(){if(window.webPortMirrorStreamingAssets)window.webPortMirrorStreamingAssets(b);}],postRun:[]')
        open(path, 'w', encoding='utf-8', newline='\n').write(text)
        patched += 1
    if patched:
        print('loader.js: StreamingAssets mirror hooked into preRun')


write_streaming_index()
shutil.copyfile(os.path.join(files_dir, MIRROR_SOURCE), os.path.join(build, MIRROR_SCRIPT))
patch_loader_prerun()

index = os.path.join(build, 'index.html')
html = open(index, encoding='utf-8').read()
if '<script src="%s">' % MIRROR_SCRIPT not in html:
    head = '    <link rel="stylesheet" href="TemplateData/style.css">'
    if html.count(head) != 1:
        raise SystemExit('index.html: could not find the head stylesheet line')
    html = html.replace(head, head + '\n    <script src="%s"></script>' % MIRROR_SCRIPT, 1)
    # Opt in to the automatic persistent-data sync; the game's manual JS_FileSystem_Sync() calls log a
    # deprecation warning on every save without it.
    autosync = '      // config.autoSyncPersistentDataPath = true;'
    if html.count(autosync) == 1:
        html = html.replace(autosync, '      config.autoSyncPersistentDataPath = true;', 1)
    open(index, 'w', encoding='utf-8', newline='\n').write(html)
    print('index.html: StreamingAssets mirror installed')

if 'webPortStart' not in html:
    marker = '      document.body.appendChild(script);'
    if html.count(marker) != 1:
        raise SystemExit('index.html: could not find the loader start line')
    html = html.replace(marker, open(os.path.join(files_dir, 'loader-snippet.js'), encoding='utf-8').read().rstrip('\n').replace('// Web Port', '      // Web Port', 1))
    open(index, 'w', encoding='utf-8', newline='\n').write(html)
    print('index.html: joiner installed')
print('manifest:', json.dumps(manifest))
