CXX ?= g++
CXXFLAGS := -O3 -std=c++17 -fPIC -shared -pthread

roadnet/libfit.so: roadnet/native.cpp
	$(CXX) $(CXXFLAGS) $< -o $@

.PHONY: data test test-js test-brief-big clean server
data:
	python3 -m roadnet.generate

test:
	python3 -m unittest discover -s tests -v

test-js:
	node --test tests/frontend.test.js tests/frontend_briefing.test.js

test-brief-big:
	ROADNET_BRIEF_BIG_N=2000000 python3 -m unittest tests.test_briefing.TestBigDataBrowseBudget -v

server:
	python3 -m roadnet.server

clean:
	rm -f roadnet/libfit.so
	rm -rf runs
