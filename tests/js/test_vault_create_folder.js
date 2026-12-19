// Creating a folder from the vault tree: the right parent, a safe cancel, failures that do no harm.
const fs = require('fs');
const assert = require('assert');
const path = require('path');

const consoleSource = fs.readFileSync(path.join(__dirname, '../../dashboard/console.js'), 'utf8');

// Cut one indented async function out of console.js, from its signature to its closing brace.
const extractAsync = (signature) =>
  consoleSource.match(new RegExp('\\tasync function ' + signature + ' \\{[\\s\\S]*?\\n\\t\\}'))[0];

// _vtAddFolder asks for a name and posts through two shared helpers, so those run for real too.
const sharedHelpers = ['_fileOpError\\(\\w+, \\w+\\)', '_askFileName\\(\\w+, \\w+\\)'].map(extractAsync);
const addFolderSource = [
  ...sharedHelpers,
  consoleSource.match(/\tasync function _vtAddFolder\(\w+, \w+\) \{[\s\S]*?\n\t\}/)[0],
].join('\n');

const plainWindow = { t: (key) => key };

// Build _vtAddFolder against fakes and run it once, recording what it did.
async function addFolder(rel, isDir, typedName, serverAccepts = true, fakeWindow = plainWindow) {
  const record = { calls: [], reveals: [], errors: [] };
  const fakeFetch = async (url, opts) => {
    record.calls.push({ url, fields: Object.fromEntries(opts.body) });
    const reply = serverAccepts ? { ok: true } : { error: 'Cannot create' };
    return { ok: serverAccepts, json: async () => reply };
  };
  const build = new Function(
    'prompt',
    'FormData',
    'fbrain',
    'fetch',
    '_vtRevealInTree',
    'alert',
    'window',
    addFolderSource + ';return _vtAddFolder',
  );
  const vtAddFolder = build(
    () => typedName,
    FormData,
    () => 'brain',
    fakeFetch,
    async (...args) => record.reveals.push(args),
    (message) => record.errors.push(message),
    fakeWindow,
  );
  await vtAddFolder(rel, isDir);
  return record;
}

// A window whose name box types "Child" and records what the save handler answered.
function windowWithNameBox(answers) {
  return {
    t: (key) => key,
    NaotaTextEdit: {
      open: async (options) => {
        const problem = await options.save('Child');
        answers.push(problem);
        return !problem;
      },
    },
  };
}

async function main() {
  // Clicking a folder creates the child inside it and reveals it in the tree.
  const inFolder = await addFolder('brain/Parent', true, 'Child');
  assert.equal(inFolder.calls[0].url, '/files/mkdir');
  assert.deepStrictEqual(inFolder.calls[0].fields, {
    brain: 'brain',
    path: 'brain/Parent',
    name: 'Child',
  });
  assert.deepStrictEqual(inFolder.reveals, [['brain/Parent/Child', true]]);

  // Clicking a file creates a sibling in the file's folder.
  const nextToFile = await addFolder('brain/Parent/note.md', false, 'Sibling');
  assert.equal(nextToFile.calls[0].fields.path, 'brain/Parent');

  // Cancelling the prompt sends nothing.
  const cancelled = await addFolder('brain', true, null);
  assert.equal(cancelled.calls.length, 0);

  // A refusal reveals nothing and shows the server's message.
  const refusedPlain = await addFolder('brain', true, 'Child', false);
  assert.equal(refusedPlain.reveals.length, 0);
  assert.deepStrictEqual(refusedPlain.errors, ['Cannot create']);

  // With the name box present (the usual case) the server's message goes back into the open box:
  // no browser alert, and nothing is revealed until a name is accepted.
  const boxAnswers = [];
  const refusedInBox = await addFolder(
    'brain',
    true,
    'unused',
    false,
    windowWithNameBox(boxAnswers),
  );
  assert.deepStrictEqual(boxAnswers, ['Cannot create']);
  assert.equal(refusedInBox.reveals.length, 0);
  assert.equal(refusedInBox.errors.length, 0);

  const acceptedInBox = await addFolder(
    'brain/Parent',
    true,
    'unused',
    true,
    windowWithNameBox([]),
  );
  assert.deepStrictEqual(acceptedInBox.reveals, [['brain/Parent/Child', true]]);

  console.log('OK create folder uses selected parent; cancellation and failures are safe');
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
