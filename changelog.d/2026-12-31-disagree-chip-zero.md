## 2026-12-31 (IN-1896)

- The Disagree chip's sensor (`sensor.filament_iq_disagree`) now sends its state as text. With no open record the state was the number 0, which AppDaemon leaves out of the request, so HA refused it (400) at every AppDaemon start and the chip never had a sensor. Now "0" goes through, and the count reads the same.
