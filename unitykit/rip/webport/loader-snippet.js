// Web Port: start the file joiner (sw.js) first, so split build files load as whole files.
      function webPortStart() { document.body.appendChild(script); }
      if ('serviceWorker' in navigator) {
        navigator.serviceWorker.register('sw.js').then(function () {
          return navigator.serviceWorker.ready;
        }).then(function (reg) {
          if (navigator.serviceWorker.controller) { return; }
          return new Promise(function (resolve) {
            navigator.serviceWorker.addEventListener('controllerchange', resolve, { once: true });
            if (reg.active) { reg.active.postMessage('claim'); }
          });
        }).then(webPortStart, function (err) {
          unityShowBanner('Could not start the file loader (sw.js): ' + err, 'error');
        });
      } else {
        unityShowBanner('This page needs service workers to load the game files. Open it over http://localhost or https.', 'error');
      }
