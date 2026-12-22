// Node 26 removed buffer.SlowBuffer, which an old dependency of the app (jwa) still touches at import time.
// The app targets Node 22/24; this keeps it unmodified while running on a newer Node.
const buffer = require("buffer");
if (!buffer.SlowBuffer) buffer.SlowBuffer = function SlowBuffer() {};
