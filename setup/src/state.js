// SPDX-License-Identifier: AGPL-3.0-only
// The page's view state: hero -> path -> ai -> progress -> done | failed.
// A view is {name, path}; transitions are pure.

// The view reached by `action` from `name`, or null when the action is not allowed there.
function viewTarget(name, action) {
  switch (name) {
    case 'hero': return action === 'choose' ? 'path' : null;
    case 'path': return action === 'back' ? 'hero' : action === 'next' ? 'ai' : null;
    case 'ai': return action === 'back' ? 'path' : action === 'next' ? 'progress' : null;
    case 'progress': return action === 'done' ? 'done' : action === 'fail' ? 'failed' : null;
    case 'failed': return action === 'retry' ? 'progress' : null;
    default: return null;
  }
}

export function viewStart() {
  return { name: 'hero', path: null };
}

export function viewCanGo(view, action) {
  return viewTarget(view.name, action) !== null;
}

export function viewGo(view, action, path) {
  const name = viewTarget(view.name, action);
  if (name === null) throw new Error('cannot ' + action + ' from ' + view.name);
  if (action === 'choose') {
    if (path !== 'cloud' && path !== 'linux' && path !== 'mac') throw new Error('unknown path');
    return { name, path };
  }
  return { name, path: name === 'hero' ? null : view.path };
}

// A server may exist (and be billed) from the progress view on, until setup is done.
export function viewHoldsServer(view) {
  return view.name === 'progress' || view.name === 'failed';
}
