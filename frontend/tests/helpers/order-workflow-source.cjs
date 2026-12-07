const fs = require('node:fs');
const path = require('node:path');

module.exports = function orderWorkflowSource() {
  const src = path.join(__dirname, '../../src');
  function files(dir) {
    return fs.readdirSync(dir, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name)).flatMap(entry => {
      const file = path.join(dir, entry.name);
      return entry.isDirectory() ? files(file) : /\.tsx?$/.test(file) ? [file] : [];
    });
  }
  return [path.join(src, 'pages/orders/[id]/workflow-v2.tsx'), ...files(path.join(src, 'features/order-workflow'))]
    .map(file => fs.readFileSync(file, 'utf8')).join('\n');
};
