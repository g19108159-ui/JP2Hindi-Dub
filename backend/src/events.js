import { EventEmitter } from 'node:events';

class JobEventBroker extends EventEmitter {
  constructor() {
    super();
    this.setMaxListeners(0);
  }

  publish(jobId, event) {
    this.emit(`job:${jobId}`, event);
  }

  subscribe(jobId, listener) {
    const channel = `job:${jobId}`;
    this.on(channel, listener);
    return () => this.off(channel, listener);
  }
}

export const broker = new JobEventBroker();
