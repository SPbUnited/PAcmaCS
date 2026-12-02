import { io } from "socket.io-client";
import { EventEmitter } from "events";

export const socket = io("http://localhost:8100");
export const bus = new EventEmitter();

socket.onAny((event, data) => {
  bus.emit(event, data);
});

socket.on("connect", () => console.log("Connected to backend"));
socket.on("disconnect", () => console.log("Disconnected from backend"));

const subscribedTopics = new Set<string>();
export function subscribeToTopic(topic: string) {
  if (subscribedTopics.has(topic)) return;
  subscribedTopics.add(topic);

  socket.on(topic, (payload) => {
    bus.emit(topic, payload);
  });
}

export function sendMessage(topic: string, payload: any) {
  socket.emit(topic, payload);
}

let robotStatusWatchers = 0;

socket.on("connect", () => {
  if (robotStatusWatchers > 0) socket.emit("watch_robot_status", true);
});

export function watchRobotStatus(listener: (payload: unknown) => void): () => void {
  bus.on("update_robot_status", listener);
  if (++robotStatusWatchers === 1 && socket.connected) socket.emit("watch_robot_status", true);
  return () => {
    bus.off("update_robot_status", listener);
    if (--robotStatusWatchers === 0 && socket.connected) socket.emit("watch_robot_status", false);
  };
}
