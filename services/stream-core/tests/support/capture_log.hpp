#pragma once

// Captura lo que el módulo de logs escribe en stdout durante el alcance (pruebas de un solo hilo).
#include <iostream>
#include <sstream>
#include <string>

namespace stream::testing {

class CaptureLog {
 public:
  CaptureLog() : previous_(std::cout.rdbuf(captured_.rdbuf())) {}
  ~CaptureLog() { std::cout.rdbuf(previous_); }
  CaptureLog(const CaptureLog&) = delete;
  CaptureLog& operator=(const CaptureLog&) = delete;

  std::string str() const { return captured_.str(); }

 private:
  std::ostringstream captured_;
  std::streambuf* previous_;
};

}  // namespace stream::testing
