/* The "life of the brain" timelapse in graph.js.

       node tests/js/test_graph_timelapse.js

   No browser needed: ForceGraph is replaced by a stand-in that records every graphData()
   write, so the test can replay the film frame by frame. */

// graph.js attaches its class to `window`, and only asks `document` for a canvas context.
global.window = global;
global.document = { createElement: () => ({ getContext: () => null }) };
const dispatchedTypes = [];
global.window.dispatchEvent = (event) => {
  dispatchedTypes.push(event && event.type);
};

require('../../dashboard/graph.js');
const NaotaGraph = window.NaotaGraph;

let failureCount = 0;
function check(label, passed) {
  console.log((passed ? 'ok  ' : 'FAIL ') + label);
  if (!passed) failureCount++;
}
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// Every graphData(value) call is copied here, in order.
const recordedFrames = [];
function makeRecordingGraph(startData) {
  let current = startData;
  const graph = {
    graphData(next) {
      if (next === undefined) return current;
      current = next;
      recordedFrames.push({ nodes: next.nodes.slice(), links: next.links.slice() });
      return graph;
    },
    warmupTicks() {
      return graph;
    },
  };
  return graph;
}

// A fake vault: six notes listed out of birth order, with a few cross links.
const birthTimes = { e: 50, a: 10, c: 30, f: 60, b: 20, d: 40 };
const vaultNodes = Object.entries(birthTimes).map(([id, t]) => ({ id, label: id, t, links: 0 }));
const vaultLinks = [
  ['a', 'b'],
  ['a', 'f'],
  ['c', 'd'],
  ['e', 'b'],
].map(([source, target]) => ({ source, target }));
const birthOrder = ['a', 'b', 'c', 'd', 'e', 'f'];

const isFullNetwork = (data) => data.nodes.length === 6 && data.links.length === 4;

async function playWholeFilm(graphView) {
  check('trước khi chạy: timelapseRunning là false', graphView.timelapseRunning === false);
  // One fixed beat per note (60ms here to stay quick), so six notes make six beats and a
  // thicker brain makes a longer film.
  check('startTimelapse trả về true', graphView.startTimelapse(60) === true);
  check('trong lúc chạy: timelapseRunning là true', graphView.timelapseRunning === true);
  check(
    'khung đầu tiên là bộ não rỗng',
    recordedFrames[0].nodes.length === 0 && recordedFrames[0].links.length === 0,
  );
  check('bấm start lần nữa khi đang chạy thì trả false', graphView.startTimelapse(60) === false);

  // Six beats of 60ms, plus generous slack.
  await wait(800);

  check('phim xong: timelapseRunning về false', graphView.timelapseRunning === false);
  check('có phát sự kiện naota-timelapse-end', dispatchedTypes.includes('naota-timelapse-end'));
}

function checkFrameSequence() {
  // Drop the empty opening frame and the closing restore frame; what is left is the growth.
  const growthFrames = recordedFrames.slice(1, -1);
  check('mỗi nhịp thêm đúng một note, sáu note là sáu khung', growthFrames.length === 6);
  check(
    'mỗi khung hơn khung trước đúng một node',
    growthFrames.every((frame, index) => frame.nodes.length === index + 1),
  );
  check(
    'node xuất hiện theo đúng thứ tự ra đời',
    growthFrames.every((frame) => frame.nodes.every((node, i) => node.id === birthOrder[i])),
  );
  check(
    'một link chỉ hiện khi cả hai đầu đều đã có',
    growthFrames.every((frame) => {
      const shown = new Set(frame.nodes.map((node) => node.id));
      return frame.links.every((link) => shown.has(link.source) && shown.has(link.target));
    }),
  );
  // With only a and b born, the a-b link must be there and the a-f link must not.
  const twoNoteFrame = growthFrames.find((frame) => frame.nodes.length === 2);
  check(
    'khung có a và b: đã có link a-b, chưa có link tới f',
    !!twoNoteFrame &&
      twoNoteFrame.links.some((link) => link.source === 'a' && link.target === 'b') &&
      !twoNoteFrame.links.some((link) => link.target === 'f'),
  );

  check(
    'khung cuối trả lại đủ mạng: 6 node, 4 link',
    isFullNetwork(recordedFrames[recordedFrames.length - 1]),
  );
  check(
    'toạ độ node bị xoá (fx, fy là null) để d3 xếp lại từ đầu',
    vaultNodes.every((node) => node.fx === null && node.fy === null),
  );
}

async function stopHalfway(graphView) {
  // A slow beat keeps the film far from its end when stop is pressed.
  dispatchedTypes.length = 0;
  graphView.startTimelapse(10000);
  await wait(200);
  graphView.stopTimelapse();
  check('dừng giữa phim: đủ mạng hiện lại ngay', isFullNetwork(graphView.graph.graphData()));
  check('dừng giữa phim: vẫn phát sự kiện end', dispatchedTypes.includes('naota-timelapse-end'));
  check('sau khi dừng: timelapseRunning là false', graphView.timelapseRunning === false);
}

(async () => {
  const graphView = new NaotaGraph({}, {});
  graphView.graph = makeRecordingGraph({ nodes: vaultNodes, links: vaultLinks });

  await playWholeFilm(graphView);
  checkFrameSequence();
  await stopHalfway(graphView);

  console.log();
  if (failureCount) {
    console.log(`FAIL ${failureCount} test`);
    process.exit(1);
  }
  console.log('TẤT CẢ PASS');
})();
