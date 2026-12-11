// Web worker for recorder.js: gets one decoded video frame and sends it back as a JPEG.
// recorder.js only posts the next frame after the answer, so one frame at a time.
"use strict";
let canvas, context;
self.onmessage = async ({data:frame}) => {
  try {
    // new canvas only when the video size changed
    if (!canvas || canvas.width !== frame.displayWidth || canvas.height !== frame.displayHeight) {
      canvas = new OffscreenCanvas(frame.displayWidth, frame.displayHeight);
      context = canvas.getContext("2d", {alpha:false});
    }
    context.drawImage(frame, 0, 0, canvas.width, canvas.height);
    const jpeg = await canvas.convertToBlob({type:"image/jpeg", quality:0.94});
    self.postMessage({jpeg});
  } catch (error) {
    self.postMessage({error:error.message});
  } finally {
    frame.close();
  }
};
