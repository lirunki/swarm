"use strict";

let passiveSquareSink;

function setPassiveSquareSink(sink) {
  passiveSquareSink = typeof sink === "function" ? sink : undefined;
  return () => {
    if (passiveSquareSink === sink) passiveSquareSink = undefined;
  };
}

function publishPassiveSquare(message) {
  if (!passiveSquareSink) return false;
  try {
    return passiveSquareSink(message) === true;
  } catch (_) {
    return false;
  }
}

module.exports = { publishPassiveSquare, setPassiveSquareSink };
