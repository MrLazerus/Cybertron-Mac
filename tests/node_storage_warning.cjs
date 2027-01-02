// Node 25+ warns when a page module touches localStorage and no --localstorage-file was given.
// Leave out only that warning; every other warning and error is still printed.
'use strict';

const message = 'localStorage is not available because --localstorage-file was not provided.';

function isStorageWarning(warning) {
  return warning instanceof Error &&
    warning.name === 'ExperimentalWarning' &&
    warning.message === message;
}

for (const listener of process.listeners('warning')) {
  process.removeListener('warning', listener);
  process.on('warning', function filtered(warning) {
    if (isStorageWarning(warning)) return;
    return listener.apply(this, arguments);
  });
}
