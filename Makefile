CXX ?= g++
CXXFLAGS := -O3 -std=c++17 -fPIC -shared -pthread

roadnet/libfit.so: roadnet/native.cpp
	$(CXX) $(CXXFLAGS) $< -o $@

.PHONY: data test clean server
data:
	python3 -m roadnet.generate

test:
	python3 -m unittest discover -s tests -v

server:
	python3 -m roadnet.server

clean:
	rm -f roadnet/libfit.so
	rm -rf runs
